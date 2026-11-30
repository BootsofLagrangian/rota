"""Clipboard helpers: selection cleanup, OS clipboard writers (tmux, WSL, Wayland, X11), copy toasts."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading

from textual.app import App

WSL_CLIP_PATHS = ("/mnt/c/Windows/System32/clip.exe", "/mnt/c/WINDOWS/system32/clip.exe")
_CLIP_LOCK = threading.Lock()
_clip_pending: str | None = None
_clip_worker_active = False


def clean_selected_text(raw: str | None) -> str:
    """Strip fixed-width right-padding spaces added by `fit()` while keeping line breaks and indentation."""
    if not raw:
        return ""
    cleaned = "\n".join(line.rstrip(" ") for line in raw.splitlines()).strip("\n")
    return cleaned if cleaned.strip() else ""


def _write_external_clipboard(text: str) -> None:
    """Best-effort sync to tmux paste buffer + OS clipboard (WSL clip.exe / macOS / Wayland / X11)."""
    utf8 = text.encode("utf-8")
    if os.environ.get("TMUX"):
        tmux_bin = shutil.which("tmux")
        if tmux_bin:
            try:
                subprocess.run(
                    [tmux_bin, "load-buffer", "-w", "-"],
                    input=utf8,
                    timeout=1.5,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    clip_exe = shutil.which("clip.exe") or next((p for p in WSL_CLIP_PATHS if os.path.isfile(p)), None)
    if clip_exe:
        try:
            # `utf-16` prepends the UTF-16LE BOM (FF FE) so clip.exe preserves Korean & Unicode glyphs.
            res = subprocess.run(
                [clip_exe],
                input=text.encode("utf-16"),
                timeout=1.5,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    candidates: list[list[str]] = []
    if sys.platform == "darwin" and (pbcopy := shutil.which("pbcopy")):
        candidates.append([pbcopy])
    if os.environ.get("WAYLAND_DISPLAY") and (wl_copy := shutil.which("wl-copy")):
        candidates.append([wl_copy])
    if os.environ.get("DISPLAY"):
        if xclip := shutil.which("xclip"):
            candidates.append([xclip, "-selection", "clipboard"])
        elif xsel := shutil.which("xsel"):
            candidates.append([xsel, "--clipboard", "--input"])
    for argv in candidates:
        try:
            res = subprocess.run(
                argv,
                input=utf8,
                timeout=1.5,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            continue


def _drain_external_clipboard() -> None:
    global _clip_pending, _clip_worker_active
    try:
        while True:
            with _CLIP_LOCK:
                text = _clip_pending
                _clip_pending = None
                if text is None:
                    _clip_worker_active = False
                    return
            try:
                _write_external_clipboard(text)
            except Exception:
                pass
    finally:
        with _CLIP_LOCK:
            _clip_worker_active = False


def copy_text_everywhere(app: App, text: str) -> None:
    """Copy via OSC 52 (`app.copy_to_clipboard`) and asynchronously mirror to tmux/OS clipboards."""
    global _clip_pending, _clip_worker_active
    app.copy_to_clipboard(text)
    if getattr(app, "is_headless", False):
        return
    with _CLIP_LOCK:
        _clip_pending = text
        if _clip_worker_active:
            return
        _clip_worker_active = True
    threading.Thread(target=_drain_external_clipboard, daemon=True).start()


def copy_preview_label(text: str) -> tuple[str, str]:
    """Return `(short_preview, meta)` for copy confirmation toasts and `#status`."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = re.sub(r"\s+", " ", lines[0]) if lines else text.strip()
    preview = f'"{first[:26]}…"' if len(first) > 27 else f'"{first}"'
    total_lines = text.count("\n") + 1
    meta = f"{total_lines} lines · {len(text)} chars" if total_lines > 1 else f"{len(text)} chars"
    return preview, meta
