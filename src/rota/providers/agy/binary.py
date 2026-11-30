# Adapted from antigravity-swap 0.3.0 (MIT), Copyright (c) 2026 hrmasss.
# See LICENSES/antigravity-swap.txt and docs/upstream.md.

"""Everything that touches the agy binary or an agy directory."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rota.providers.agy import paths
from rota.providers.agy.credentials import FileBackend
from rota.providers.agy.store import load_cred

QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|Individual quota reached|\bcode 429\b", re.I)
RESET_RE = re.compile(r"Resets in\s+((?:\d+h)?\s*(?:\d+m)?\s*(?:\d+(?:\.\d+)?s)?)", re.I)
SIGNIN_RE = re.compile(r"Authentication required|Please visit the URL to log in|Please sign in", re.I)
VERIFY_RE = re.compile(r"Verify your account|not eligible for Antigravity", re.I)

SHARED_HISTORY = ("conversations", "brain", "annotations", "knowledge")


class AgyNotFound(Exception):
    pass


def find_agy(configured: str = "") -> list[str]:
    """The command that runs agy, as an argv prefix. ``ROTA_AGY`` beats ``agy.path``."""
    cand = os.environ.get("ROTA_AGY", "") or configured
    if cand:
        if Path(cand).suffix == ".py":
            import sys

            return [sys.executable, cand]
        return [cand]
    found = shutil.which("agy")
    if found:
        return [found]
    for p in (
        Path.home() / ".local" / "bin" / "agy",
        Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
    ):
        if p.is_file():
            return [str(p)]
    raise AgyNotFound("agy not found on PATH; point ROTA_AGY at the agy binary")


def dir_args(gdir: Path | None) -> list[str]:
    return [f"--gemini_dir={gdir}"] if gdir is not None else []


@dataclass
class Check:
    ok: bool
    kind: str  # ok | signin | verify | error | timeout
    message: str = ""


def classify_failure(text: str) -> str:
    if VERIFY_RE.search(text):
        return "verify"
    if SIGNIN_RE.search(text):
        return "signin"
    if QUOTA_RE.search(text):
        return "quota"
    return "error"


def check_login(agy: list[str], gdir: Path | None, timeout: float = 60) -> Check:
    """Run ``agy models``: proves the login works and renews an expired access token.

    It lists models and spends no quota. agy writes the renewed token back itself.
    """
    try:
        r = subprocess.run(
            agy + dir_args(gdir) + ["models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return Check(False, "timeout", f"agy models did not answer in {timeout:.0f}s")
    except OSError as e:
        return Check(False, "error", str(e))
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode == 0:
        return Check(True, "ok")
    kind = classify_failure(out)
    return Check(False, kind if kind != "quota" else "error", kind)


def parse_reset(text: str) -> float | None:
    """Seconds until reset from 'Resets in 4h42m2s'. The last match wins."""
    matches = [m.group(1) for m in RESET_RE.finditer(text) if m.group(1).strip()]
    if not matches:
        return None
    s = matches[-1].replace(" ", "")
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)([hms])", s):
        total += float(num) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total or None


# --- session directories ---------------------------------------------------------------


def prepare_session(slot: int, share_history: bool = False, default_gdir: Path | None = None) -> Path:
    """Make ``sessions/<slot>`` a ready agy directory for that account and return it."""
    default_gdir = default_gdir or paths.gemini_dir()
    sdir = paths.session_dir(slot)
    scli = paths.cli_dir(sdir)
    scli.mkdir(parents=True, exist_ok=True)

    stored = load_cred(slot)
    fb = FileBackend(sdir)
    current = fb.read() if fb.path.exists() else None
    if stored is not None and (
        current is None
        or not current.identity().matches(stored.identity().email, stored.identity().sub)
        or stored.newer_than(current)
    ):
        fb.write(stored)

    dcli = paths.cli_dir(default_gdir)
    if (dcli / "settings.json").is_file():
        shutil.copy2(dcli / "settings.json", scli / "settings.json")
    if (default_gdir / "config").is_dir():
        shutil.copytree(default_gdir / "config", sdir / "config", dirs_exist_ok=True)
    _link(dcli / "skills", scli / "skills")
    _carry_onboarding(dcli, scli)
    for name in SHARED_HISTORY:
        if share_history:
            _share(dcli / name, scli / name)
        else:
            _unshare(scli / name)
    return sdir


def _carry_onboarding(dcli: Path, scli: Path) -> None:
    """A session directory that only ever ran print mode has never finished agy's first-run
    screens, so its TUI would open on the theme picker instead of the conversation. The
    choices made there live server-side per account; the local file only records that the
    screens were done. Copy that record from the default directory when it says so."""
    src = dcli / "cache" / "onboarding.json"
    dst = scli / "cache" / "onboarding.json"
    try:
        done = json.loads(src.read_text(encoding="utf-8")).get("onboardingComplete") is True
    except (OSError, ValueError):
        return
    if not done:
        return
    try:
        if json.loads(dst.read_text(encoding="utf-8")).get("onboardingComplete") is True:
            return
    except (OSError, ValueError):
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _link(src: Path, dst: Path) -> None:
    if not src.exists() or dst.is_symlink() or dst.exists():
        return
    try:
        dst.symlink_to(src, target_is_directory=src.is_dir())
    except OSError:
        pass


def _share(src: Path, dst: Path) -> None:
    """Point ``dst`` at ``src``. Anything already in ``dst`` is moved over first, never lost."""
    src.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        if Path(os.readlink(dst)) == src:
            return
        dst.unlink()
    elif dst.is_dir():
        for item in dst.iterdir():
            target = src / item.name
            if not target.exists():
                shutil.move(str(item), str(target))
        shutil.rmtree(dst, ignore_errors=True)
    dst.symlink_to(src, target_is_directory=True)


def _unshare(dst: Path) -> None:
    if dst.is_symlink():
        dst.unlink()
        dst.mkdir()
