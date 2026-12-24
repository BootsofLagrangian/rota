"""AGY lifecycle regressions, using isolated stores and simulated CLI/RPC responses."""

import base64
import json
import os
import time
import urllib.error

import pytest

from rota.domain.models import Benefit
from rota.domain.rotation import Policy, decide
from rota.providers.agy import binary as agy
from rota.providers.agy import paths
from rota.providers.agy import quota as usage
from rota.providers.agy.backend import AgyBackend
from rota.providers.agy.credentials import Backend, Credential, CredentialError, FileBackend, jwt_claims
from rota.providers.agy.files import write_json
from rota.providers.agy.manager import Manager, SwitchError
from rota.providers.agy.settings import Settings
from rota.providers.agy.store import Account, Registry, StoreError, load_cred, save_cred, usage_path
from rota.providers.builtin import AgyProvider


def credential(email="one@example.test", *, expiry=None, token="access", claims=None, refresh="refresh"):
    data = {
        "token": {
            "access_token": token,
            "refresh_token": refresh,
            "expiry": expiry or "2099-01-01T00:00:00Z",
        },
        "id_token_email": email,
        "auth_method": "oauth",
        "extra": {"preserved": True},
    }
    if claims is not None:
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        data["id_token"] = f"header.{payload}.signature"
    return Credential(json.dumps(data))


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("ROTA_HOME", str(tmp_path / "store"))
    monkeypatch.setenv("ROTA_GEMINI_DIR", str(tmp_path / "gemini"))
    monkeypatch.setenv("ROTA_AGY_BACKEND", "file")
    monkeypatch.setattr(Manager, "agy_cmd", lambda self: ["agy-fixture"])
    monkeypatch.setattr(usage, "_call", lambda *a: pytest.fail("unexpected network access"))
    return AgyBackend()


def seed(backend, *, active=True):
    one, two = credential(), credential("two@example.test")
    Registry(
        accounts=[Account(1, "one@example.test", alias="first"), Account(2, "two@example.test")],
        mappings={"/work/project": 1},
    ).save()
    save_cred(1, one)
    save_cred(2, two)
    if active:
        backend.manager.backend.write(one)
    return one, two


def reading(ts=None):
    return {
        "ts": ts or time.time(),
        "project": "test-project",
        "groups": [
            {
                "display_name": "Gemini Models",
                "buckets": [
                    {
                        "bucket_id": "gemini-5h",
                        "remaining_fraction": 0.8,
                        "reset_time": "2099-01-01T00:00:00Z",
                    }
                ],
            }
        ],
    }


@pytest.mark.parametrize("claims", [None, {"email": "jwt@example.test", "sub": "123"}])
def test_new_and_old_login_identity(claims):
    cred = credential(claims=claims)
    assert cred.identity().email == ("jwt@example.test" if claims else "one@example.test")
    assert cred.data["extra"] == {"preserved": True}
    assert not cred.expired(0)


@pytest.mark.parametrize("value", ["", "x.%%%.x", "x.W10.x", None])
def test_bad_jwt_falls_back_to_email(value):
    data = credential().data
    data["id_token"] = value
    assert Credential(json.dumps(data)).identity().email == "one@example.test"
    assert jwt_claims(value) == {}


def test_register_keeps_active_login_and_reuses_slot(backend, tmp_path):
    one, _ = seed(backend)
    profile = tmp_path / "enrollment"
    new = credential("new@example.test")
    FileBackend(profile).write(new)
    assert backend.register(profile) == "Added account 3: new@example.test"
    assert backend.manager.current_login().raw == one.raw
    assert load_cred(3).raw == new.raw
    assert backend.register(profile).startswith("Updated account 3")
    assert Registry.load().mappings == {"/work/project": 1}
    if os.name != "nt":
        assert (paths.credentials_dir().stat().st_mode & 0o777) == 0o700
        assert (paths.credentials_dir() / "3.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "content", ["{broken", "[]", '{"schemaVersion":2}', '{"accounts":[{"slot":1},{"slot":1}]}']
)
def test_corrupt_registry_is_not_overwritten(backend, content):
    paths.accounts_file().parent.mkdir(parents=True)
    paths.accounts_file().write_text(content)
    with pytest.raises(StoreError):
        backend.snapshot()
    assert paths.accounts_file().read_text() == content


def test_snapshot_preserves_legacy_cache_flags_and_unknown_fields(backend, monkeypatch):
    seed(backend)
    reg = json.loads(paths.accounts_file().read_text())
    reg["future"] = "keep"
    reg["accounts"][0]["future"] = "also keep"
    reg["accounts"][1].update(disabled=True, quarantined=True, limited_until=time.time() + 1000)
    write_json(paths.accounts_file(), reg)
    write_json(usage_path(1), {"status": "ok", "reading": reading()})
    rows = backend.snapshot()
    assert rows[0]["active"] and rows[0]["usage"]["gemini-5h"]["usedPct"] == 20
    assert rows[0]["usageFetchedAt"] > 0
    assert rows[1]["disabled"] and rows[1]["quarantined"] and rows[1]["limitedUntil"]
    stored = json.loads(paths.accounts_file().read_text())
    assert stored["future"] == "keep" and stored["accounts"][0]["future"] == "also keep"
    assert stored["mappings"] == {"/work/project": 1}


def test_failure_retains_reading_and_blocks_rotation(backend, monkeypatch):
    seed(backend)
    old = reading(time.time() - 500)
    write_json(usage_path(1), {"status": "ok", "reading": old})

    def unavailable(*a):
        raise usage.UsageError("network", "secret must not reach the board")

    monkeypatch.setattr("rota.providers.agy.manager.fetch", unavailable)
    provider = AgyProvider()
    provider._backend = backend
    monkeypatch.setattr(provider, "insight", lambda *a: ())
    state = provider.collect()
    assert state.accounts[0].status == "unavailable"
    assert state.accounts[0].windows[0].used == 20
    assert state.accounts[0].observed_at == old["ts"]
    assert decide(state, Policy(), time.time()).target is None
    assert "secret" not in usage_path(1).read_text()


def test_expired_inactive_login_renews_in_session_dir(backend, monkeypatch):
    one, _ = seed(backend)
    save_cred(2, credential("two@example.test", expiry="2000-01-01T00:00:00Z"))
    renewed = credential("two@example.test", token="renewed")

    def check(cmd, gdir):
        assert gdir == paths.session_dir(2)
        FileBackend(gdir).write(renewed)
        return agy.Check(True, "ok")

    monkeypatch.setattr(agy, "check_login", check)
    monkeypatch.setattr("rota.providers.agy.manager.fetch", lambda token, project, track=None: reading())
    rows = backend.snapshot()
    assert rows[1]["usageStatus"] == "ok"
    assert load_cred(2).access_token == "renewed"
    assert backend.manager.current_login().raw == one.raw


def test_http_401_renews_once_then_retries(backend, monkeypatch):
    seed(backend)
    calls = []

    def fetch(token, project, track=None):
        calls.append(token)
        if token != "renewed":
            raise usage.UsageError("auth", "rejected")
        return reading()

    def check(cmd, gdir):
        FileBackend(gdir).write(credential(token="renewed"))
        return agy.Check(True, "ok")

    monkeypatch.setattr("rota.providers.agy.manager.fetch", fetch)
    monkeypatch.setattr(agy, "check_login", check)
    reg = Registry.load()
    rec = backend.manager.refresh_usage(reg, reg.get(1), active=reg.get(1))
    assert rec["status"] == "ok" and calls == ["access", "renewed"]


def test_rejected_switch_restores_login_and_persists_quarantine(backend, monkeypatch):
    one, _ = seed(backend)
    monkeypatch.setattr(agy, "check_login", lambda *a: agy.Check(False, "signin", "TOKEN-SECRET"))
    with pytest.raises(SwitchError, match="quarantined") as error:
        backend.switch("2")
    assert "TOKEN-SECRET" not in str(error.value)
    assert backend.manager.current_login().raw == one.raw
    assert Registry.load().get(2).quarantined
    assert not paths.state_file().exists()


def test_rejected_switch_restores_absent_login(backend, monkeypatch):
    seed(backend, active=False)
    monkeypatch.setattr(agy, "check_login", lambda *a: agy.Check(False, "verify"))
    with pytest.raises(SwitchError):
        backend.switch("2")
    assert backend.manager.current_login() is None
    assert Registry.load().get(2).quarantined


def test_successful_switch_records_history_and_captures_refresh(backend, monkeypatch):
    seed(backend)
    renewed = credential("two@example.test", expiry="2099-02-01T00:00:00Z", token="renewed")

    def check(*a):
        backend.manager.backend.write(renewed)
        return agy.Check(True, "ok")

    monkeypatch.setattr(agy, "check_login", check)
    result = backend.switch("2")
    assert result["switched"] and result["verified"]
    assert backend.manager.current_login().raw == renewed.raw
    assert load_cred(2).raw == renewed.raw
    assert json.loads(paths.state_file().read_text())["switches"][-1]["slot"] == 2
    assert not backend.switch("2")["switched"]


def _switched_to_two(backend, monkeypatch):
    """Account 1 was active; rota switched to 2. Lookups stay offline on fresh cached readings."""
    seed(backend)
    for slot in (1, 2):
        write_json(usage_path(slot), {"status": "ok", "reading": reading()})
    backend.manager.settings = Settings({"switch.verify": False})
    assert backend.switch("2")["switched"]
    provider = AgyProvider()
    provider._backend = backend
    monkeypatch.setattr(provider, "insight", lambda *a: ())
    monkeypatch.setattr(provider, "model_quota", lambda *a: ([], []))
    return provider


def test_pre_switch_session_writing_its_login_back_is_followed(backend, monkeypatch):
    provider = _switched_to_two(backend, monkeypatch)
    # A session of account 1 started before the switch renews its access token and writes it back.
    renewed = credential(expiry="2099-06-01T00:00:00Z", token="renewed-by-old-session")
    backend.manager.backend.write(renewed)
    state = provider.collect()
    assert backend.manager.current_login().raw == renewed.raw  # rota never writes the store back
    assert [a.slot for a in state.accounts if a.active] == ["1"]
    assert load_cred(1).raw == renewed.raw
    assert json.loads(paths.state_file().read_text())["switches"][-1]["slot"] == 1
    assert "(was #2)" in state.notice and "wrote its login back" in state.notice and state.switched_at
    assert provider.collect().notice is None  # reported once


def test_sign_in_elsewhere_is_followed(backend, monkeypatch):
    provider = _switched_to_two(backend, monkeypatch)
    fresh = credential(expiry="2099-06-01T00:00:00Z", token="new-sign-in", refresh="new-refresh")
    backend.manager.backend.write(fresh)
    state = provider.collect()
    assert backend.manager.current_login().raw == fresh.raw
    assert [a.slot for a in state.accounts if a.active] == ["1"]
    assert load_cred(1).raw == fresh.raw
    assert "signed in outside rota" in state.notice and state.switched_at
    backend.manager.backend.write(credential(expiry="2099-07-01T00:00:00Z", refresh="new-refresh"))
    assert provider.collect().notice is None


def test_switch_to_the_live_login_records_it(backend, monkeypatch):
    provider = _switched_to_two(backend, monkeypatch)
    back = credential(expiry="2099-06-01T00:00:00Z", token="renewed-by-old-session")
    backend.manager.backend.write(back)
    assert backend.switch("1")["reason"] == "already active"
    assert json.loads(paths.state_file().read_text())["switches"][-1]["slot"] == 1
    state = provider.collect()
    assert state.notice is None and backend.manager.current_login().raw == back.raw


def test_registering_the_live_login_is_not_undone(backend, monkeypatch):
    provider = _switched_to_two(backend, monkeypatch)
    three = credential("three@example.test", refresh="three-refresh")
    backend.manager.backend.write(three)
    backend.register()
    write_json(usage_path(3), {"status": "ok", "reading": reading()})
    state = provider.collect()
    assert state.notice is None and backend.manager.current_login().raw == three.raw
    assert [a.slot for a in state.accounts if a.active] == ["3"]


def test_external_login_change_marks_the_switch_for_cooldown(backend, monkeypatch, tmp_path):
    from rota.engine.monitor import Monitor

    provider = _switched_to_two(backend, monkeypatch)
    backend.manager.backend.write(credential(token="x", refresh="new-refresh"))
    monitor = Monitor({"agy": provider}, tmp_path / "data", ledger=False)
    before = time.time()
    monitor.refresh()
    assert monitor.history.last_switch("agy") >= before


def test_session_refresh_and_slot_identity_are_checked(backend):
    seed(backend)
    newer = credential("two@example.test", expiry="2099-03-01T00:00:00Z")
    FileBackend(paths.session_dir(2)).write(newer)
    backend.manager.settings = Settings({"switch.verify": False})
    assert backend.switch("2")["switched"]
    assert backend.manager.current_login().raw == newer.raw
    save_cred(1, credential("wrong@example.test"))
    with pytest.raises(CredentialError, match="does not match"):
        backend.switch("1")


def test_global_backend_restores_original_during_inactive_refresh(backend, monkeypatch):
    one, _ = seed(backend)

    class GlobalBackend(Backend):
        cred = one

        def read(self):
            return self.cred

        def write(self, cred):
            self.cred = cred

    backend.manager.backend = GlobalBackend()
    monkeypatch.setattr(agy, "check_login", lambda *a: (_ for _ in ()).throw(RuntimeError("failed")))
    with pytest.raises(RuntimeError):
        backend.manager._renew_by_swap(["agy-fixture"], Registry.load().get(2))
    assert backend.manager.current_login().raw == one.raw
    with pytest.raises(CredentialError, match="file backend"):
        backend.check_enrollment()


def test_provider_uses_internal_backend_and_cli_add(backend, monkeypatch, tmp_path, capsys):
    from rota.cli import main

    one, _ = seed(backend)
    for slot in (1, 2):
        write_json(usage_path(slot), {"status": "ok", "reading": reading()})
    provider = AgyProvider()
    provider._backend = backend
    monkeypatch.setattr(provider, "insight", lambda *a: (Benefit("Plan", "Ultra (tier)", "meta"),))
    monkeypatch.setattr(provider, "model_quota", lambda *a: pytest.fail("summary already has Gemini"))
    state = provider.collect()
    assert state.accounts[0].active and state.accounts[0].plan == "Ultra"
    assert state.accounts[0].windows[0].used == 20
    profile = tmp_path / "new-profile"
    FileBackend(profile).write(credential("three@example.test"))
    assert main(["add", "agy", "--from-dir", str(profile)]) == 0
    assert "Added account 3" in capsys.readouterr().out
    assert backend.manager.current_login().raw == one.raw


def test_banked_resets_reach_the_card_as_coupons(backend, monkeypatch):
    from rota.providers.agy.quota import banked_resets

    for odd in (None, True, 1, "x", {}, [], [1, None]):
        assert banked_resets({"bankedResets": odd}) is None
    assert banked_resets({"bankedResets": [{"resetId": "r-4242", "claimable": True}, "junk"]}) is None
    banked = banked_resets(
        {
            "bankedResets": [
                {"remainingCount": 1, "expireTime": "2099-02-01T00:00:00Z"},
                {"remainingCount": "2", "expireTime": "2099-01-01T00:00:00Z", "resetId": "r-4242"},
                {"remainingCount": 1},
                {"remainingCount": 5, "expireTime": "2020-01-01T00:00:00Z"},  # gone
                {"remainingCount": 1, "expireTime": 4070908800000},  # not a time as agy writes it
            ]
        }
    )
    assert banked == {"available": 5, "earliestExpiresAt": "2099-01-01T00:00:00Z"}  # and no reset id
    seed(backend)
    write_json(usage_path(1), {"status": "ok", "reading": {**reading(), "banked_resets": banked}})
    write_json(usage_path(2), {"status": "ok", "reading": reading()})
    provider = AgyProvider()
    provider._backend = backend
    monkeypatch.setattr(provider, "insight", lambda *a: ())
    first, second = provider.collect().accounts
    (coupon,) = [b for b in first.benefits if b.label == "Reset coupons"]
    assert coupon.value.startswith("5 available") and coupon.expires_at == 4070908800.0
    assert [w.key for w in first.windows] == [w.key for w in second.windows] == ["gemini-5h"]
    assert not any(b.label == "Reset coupons" for b in second.benefits)


def test_rpc_falls_back_and_reloads_stale_project(monkeypatch):
    calls = []

    def rpc(host, path, body, token, track=None):
        calls.append((host, path, body))
        if host == usage.HOSTS[0]:
            raise urllib.error.URLError("offline")
        if body.get("project") == "stale":
            raise urllib.error.HTTPError("https://test", 403, "", {}, None)
        return {"cloudaicompanionProject": "fresh"} if "loadCodeAssist" in path else {"groups": []}

    monkeypatch.setattr(usage, "_call", rpc)
    result = usage.fetch("fake-token", "stale")
    assert result["host"] == usage.HOSTS[1] and result["project"] == "fresh"
    assert len(calls) == 4


def test_shared_store_lock_times_out_and_recovers(backend):
    from rota.providers.agy.files import locked

    with locked():
        with pytest.raises(TimeoutError, match="busy"):
            with locked(timeout=0):
                pytest.fail("a second handle must not acquire the shared OS lock")
    with locked(timeout=0):
        pass


def test_keyring_timeout_does_not_fall_back_to_a_different_login_store(backend, monkeypatch):
    import subprocess

    from rota.providers.agy import credentials
    from rota.providers.agy.credentials import CredentialUnavailable, MacKeychainBackend, SecretServiceBackend

    def stalled(argv, **kwargs):
        assert kwargs["timeout"] == 15
        raise subprocess.TimeoutExpired(argv, 15, output="SECRET")

    monkeypatch.setattr(credentials.subprocess, "run", stalled)
    for keyring in (MacKeychainBackend(), SecretServiceBackend()):
        with pytest.raises(CredentialUnavailable, match="timed out") as error:
            keyring.read()
        assert "SECRET" not in str(error.value)
        backend.manager.backend = keyring
        with pytest.raises(CredentialUnavailable):
            backend.manager.current_login()
    monkeypatch.delenv("ROTA_AGY_BACKEND")
    monkeypatch.setattr(credentials, "IS_WINDOWS", False)
    monkeypatch.setattr(credentials, "IS_MACOS", True)
    with pytest.raises(CredentialUnavailable):
        credentials.default_backend(paths.gemini_dir())


@pytest.mark.parametrize("active", [False, True])
def test_verification_identity_change_restores_previous_login(backend, monkeypatch, active):
    one, two = seed(backend, active=active)

    def changed_identity(*args):
        backend.manager.backend.write(credential("wrong@example.test"))
        return agy.Check(True, "ok")

    monkeypatch.setattr(agy, "check_login", changed_identity)
    with pytest.raises(SwitchError, match="login changed"):
        backend.switch("2")
    current = backend.manager.current_login()
    assert (current.raw if current else None) == (one.raw if active else None)
    assert load_cred(2).raw == two.raw
    assert not paths.state_file().exists()


@pytest.mark.parametrize("slot", ["1", "2"])
def test_remove_agy_keeps_live_login_and_session_history(backend, slot):
    from rota.providers.removal import account_key, remove_agy

    one, _ = seed(backend)
    directory = paths.session_dir(int(slot))
    FileBackend(directory).write(credential())
    (directory / "history.jsonl").write_text("keep")
    email = "one@example.test" if slot == "1" else "two@example.test"
    result = remove_agy(backend, slot, account_key("agy", slot, email))
    assert "could not" not in result
    assert Registry.load().get(int(slot)) is None
    assert load_cred(int(slot)) is None
    assert backend.manager.current_login().raw == one.raw
    assert not FileBackend(directory).path.exists()
    assert (directory / "history.jsonl").read_text() == "keep"


def test_remove_agy_checks_identity_and_preserves_files_on_save_failure(backend, monkeypatch):
    from rota.providers.removal import account_key, remove_agy

    seed(backend)
    with pytest.raises(StoreError, match="Account list changed"):
        remove_agy(backend, "2", "stale-key")
    monkeypatch.setattr(Registry, "save", lambda *a: (_ for _ in ()).throw(OSError("disk failure")))
    with pytest.raises(OSError):
        remove_agy(backend, "2", account_key("agy", "2", "two@example.test"))
    assert load_cred(2) is not None


def test_remove_agy_preserves_current_login_in_session_directory(backend):
    from rota.providers.removal import account_key, remove_agy

    one, _ = seed(backend)
    backend.manager.gdir = paths.session_dir(1)
    backend.manager.backend = FileBackend(backend.manager.gdir)
    backend.manager.backend.write(one)
    message = remove_agy(backend, "1", account_key("agy", "1", "one@example.test"))
    assert "could not" not in message
    assert backend.manager.current_login().raw == one.raw
    assert Registry.load().get(1) is None


def test_agy_force_refresh_bypasses_insight_cache_for_tier_upgrade(backend, monkeypatch):
    from rota.providers import builtin as providers

    seed(backend)
    for slot in (1, 2):
        write_json(usage_path(slot), {"status": "ok", "reading": reading()})
    rows = backend.snapshot()
    monkeypatch.setattr(backend, "snapshot", lambda force=False: rows)

    tier = {"id": "g1-ultra-lite-tier", "name": "Google AI Ultra"}
    calls = 0

    def fake_rpc(host, path, body, token, track=None):
        nonlocal calls
        calls += 1
        if tier["id"] == "ERROR":
            raise RuntimeError("transient")
        return {
            "cloudaicompanionProject": "proj-1",
            "currentTier": {"id": "free-tier"},
            "paidTier": dict(tier),
        }

    monkeypatch.setattr(providers, "agy_rpc", fake_rpc)
    provider = AgyProvider()
    provider._backend = backend

    first = provider.collect(force=False)
    assert first.accounts[0].plan == "Ultra Lite"
    assert calls == 2  # 1 loadCodeAssist call per slot

    # Upgrade to $200 Ultra: regular collect uses cache; force=True bypasses INSIGHT_TTL immediately.
    tier["id"] = "g1-ultra-tier"
    cached = provider.collect(force=False)
    assert cached.accounts[0].plan == "Ultra Lite"
    assert calls == 2

    refreshed = provider.collect(force=True)
    assert refreshed.accounts[0].plan == "Ultra"
    assert calls == 4

    # Transient RPC failure on force=True preserves the last known plan instead of clearing it.
    tier["id"] = "ERROR"
    fallback = provider.collect(force=True)
    assert fallback.accounts[0].plan == "Ultra"


def test_file_backend_follows_agy_unified_sign_in(tmp_path):
    """agy 1.6.1 reads antigravity-oauth-token-unified while the -unified-session marker exists, else the old file."""
    gdir = tmp_path / "gemini"
    old, new = credential("old@example.test"), credential("new@example.test")
    fb = FileBackend(gdir)
    fb.write(old)
    assert fb.path == paths.token_file(gdir) and fb.read().raw == old.raw
    paths.unified_token_file(gdir).write_text(new.raw)
    assert fb.read().raw == old.raw  # no marker: agy ignores the unified file
    paths.unified_marker(gdir).touch()
    assert fb.path == paths.unified_token_file(gdir) and fb.read().raw == new.raw
    fb.write(credential("third@example.test"))
    assert fb.read().identity().email == "third@example.test"
    assert paths.token_file(gdir).read_text() == old.raw
    fb.delete()
    assert not paths.unified_token_file(gdir).exists() and fb.read() is None


def test_unified_sign_in_is_seen_registered_and_switched(backend):
    """2026-12-19 on a server: after /logout and the unified sign-in, the old token file was gone and rota saw
    no agy login at all, so the account could not be added back."""
    gdir = paths.gemini_dir()
    one, two = seed(backend, active=False)
    paths.cli_dir(gdir).mkdir(parents=True, exist_ok=True)
    paths.unified_marker(gdir).touch()
    paths.unified_token_file(gdir).write_text(two.raw)
    manager = Manager(backend=FileBackend(gdir))
    reg = Registry.load()
    assert manager.active(reg).slot == 2
    manager.switch(reg, reg.get(1), verify=False)
    assert Credential(paths.unified_token_file(gdir).read_text()).identity().email == "one@example.test"
    assert not paths.token_file(gdir).exists()
    assert manager.active(reg).slot == 1


def test_rpc_sends_the_login_account_track(monkeypatch):
    """2026-12-19: a login from agy's unified sign-in got no project (so no quota) without this header."""
    from rota.providers.agy import rpc

    sent = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout):
        sent.append({k.lower(): v for k, v in req.header_items()})
        return Answer()

    monkeypatch.setattr(rpc, "agy_version", lambda: "1.6.1")
    monkeypatch.setattr(rpc.urllib.request, "urlopen", urlopen)
    rpc.agy_rpc("host.example.test", "/v1internal:loadCodeAssist", {}, "fake-token", "consumer")
    rpc.agy_rpc("host.example.test", "/v1internal:loadCodeAssist", {}, "fake-token")
    assert sent[0]["x-aicode-account-track"] == "consumer"
    assert "x-aicode-account-track" not in sent[1]


@pytest.mark.parametrize(("method", "track"), [("consumer", "consumer"), ("Weird Value", None), (None, None)])
def test_account_track_comes_from_auth_method(method, track):
    data = credential().data
    data["auth_method"] = method
    assert Credential(json.dumps(data)).account_track == track


def test_quota_and_plan_lookups_carry_the_track(backend, monkeypatch):
    from rota.providers import builtin as providers

    one, _ = seed(backend)
    data = one.data | {"auth_method": "consumer", "unified": True}
    save_cred(1, Credential(json.dumps(data)))
    tracks = []

    def rpc(host, path, body, token, track=None):
        tracks.append((path.rsplit(":", 1)[-1], track))
        if "loadCodeAssist" in path:
            return {"cloudaicompanionProject": "aicode-consumers"}
        return {"groups": []} if "Quota" in path else {"models": {}}

    monkeypatch.setattr(usage, "_call", rpc)
    monkeypatch.setattr(providers, "agy_rpc", rpc)
    usage.fetch("fake-token", None, Credential(json.dumps(data)).account_track)
    provider = AgyProvider()
    provider._backend = backend
    provider.model_quota("1", time.time(), force=True)
    provider.insight("1", time.time(), force=True)
    assert tracks and all(t == "consumer" for _, t in tracks)
    assert {"loadCodeAssist", "retrieveUserQuotaSummary", "fetchAvailableModels"} <= {p for p, _ in tracks}


@pytest.mark.parametrize(
    ("tier_id", "override", "plan"),
    [
        ("free-tier", True, "Special"),
        ("free-tier", False, "Starter"),
        ("free-tier", None, "Starter"),
        ("g1-ultra-tier", True, "Ultra"),  # a real subscription wins over the override
    ],
)
def test_free_tier_with_granted_quota_is_told_apart(tier_id, override, plan):
    info = {"paidTier": {"id": tier_id, "name": "Antigravity Starter Quota"}}
    if override is not None:
        info["hasConsumerEntitlementOverride"] = override
    (benefit,) = AgyProvider._describe(info)
    assert benefit.value.split(" (")[0] == plan
