"""The user's other machines, whose calls and tokens the board adds to its own. Registered by name with
`rota devices add NAME`, where NAME is what `ssh NAME` takes; nothing is looked for by itself."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field

from ..domain.running import Running, merge
from . import feed

NAME = re.compile(r"[A-Za-z0-9][\w.@-]{0,99}")  # never an option of ssh
STALE_S = 90  # a device says something every 30 seconds
RETRY_S = (5, 15, 60, 300)
LINE_MAX = 32 << 20
# A shell without a login does not know ~/.local/bin on every system.
REMOTE = 'PATH="$HOME/.local/bin:$PATH" exec rota feed'
SSH = ("ssh", "-T", "-C", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
SSH += ("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "--")


def registered(history) -> list[str]:
    try:
        names = json.loads(history.get_pref("devices", "[]"))
    except ValueError:
        return []
    return [n for n in names if isinstance(n, str) and NAME.fullmatch(n)]


def register(history, names: list[str]) -> None:
    history.set_pref("devices", json.dumps(names))


@dataclass
class Device:
    name: str
    running: Running | None = None
    tokens: list[tuple] = field(default_factory=list)
    at: float = 0.0  # when it last said something
    trouble: str = "connecting"  # why it does not, "" while it does

    def note(self, now: float) -> str:
        """What a reader has to know about the age of these counts; "" when they are of this moment."""
        if not self.trouble and now - self.at < STALE_S:
            return ""
        if self.running is None:
            return self.trouble or "connecting"
        minutes = int((now - self.at) // 60)
        ago = (
            f"{minutes}m"
            if minutes < 60
            else f"{minutes // 60}h"
            if minutes < 48 * 60
            else f"{minutes // 1440}d"
        )
        return f"{ago} ago"

    def take(self, line: str, now: float) -> bool:
        """One line of its feed; True when the tokens changed."""
        data = json.loads(line)
        if data.get("v") != feed.VERSION:
            raise ValueError("needs the same rota")
        if "running" in data:
            self.running = feed.unpack(data["running"])
        if "tokens" in data:
            self.tokens = feed.tokens(data["tokens"])
        self.at, self.trouble = now, ""
        return "tokens" in data


def _reason(code: int | None, said: str) -> str:
    said = said.lower()
    if "permission denied" in said or "host key" in said:
        return "ssh refused the login"
    if code == 127 or "not found" in said:
        return "no rota there"
    if "invalid choice" in said or "unrecognized" in said:
        return "needs a newer rota"
    return "cannot connect" if code == 255 else "feed ended"


class Devices:
    """Keeps a connection to each device, in a thread of its own. What they said last is kept in the history, so
    that a board starts with it and a machine that is off keeps its share."""

    def __init__(self, history, names: list[str], command=lambda name: [*SSH, name, REMOTE]):
        self.history, self.command = history, command
        self.known = {name: self._remembered(name) for name in names}
        self._stop = threading.Event()
        self._open: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def _remembered(self, name: str) -> Device:
        device = Device(name)
        try:
            data = json.loads(self.history.get_pref(f"device:{name}") or "")
            device.running, device.at = feed.unpack(data["running"]), float(data["at"])
            device.tokens = feed.tokens(data["tokens"])
        except (ValueError, KeyError, TypeError):
            pass
        return device

    def start(self) -> None:
        for name in self.known:
            threading.Thread(target=self._keep, args=(name,), name=f"device-{name}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for process in self._open.values():
                process.terminate()

    def _keep(self, name: str) -> None:
        device, tries = self.known[name], 0
        while not self._stop.is_set():
            before = device.at
            device.trouble = self._listen(device)
            tries = 0 if device.at != before else tries + 1
            self._stop.wait(RETRY_S[min(tries, len(RETRY_S) - 1)])

    def _listen(self, device: Device) -> str:
        """Follow one connection to its end, and say why it ended."""
        try:
            process = subprocess.Popen(
                self.command(device.name),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError:
            return "no ssh here"
        with self._lock:
            self._open[device.name] = process
            if self._stop.is_set():
                process.terminate()
        said = bytearray()
        reader = threading.Thread(target=lambda: said.extend(process.stderr.read(65536)), daemon=True)
        reader.start()
        try:
            while line := process.stdout.readline(LINE_MAX):
                if device.take(line.decode("utf-8", "replace"), time.time()):
                    self._remember(device)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return "needs the same rota" if "same rota" in str(exc) else "sent something else"
        finally:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            reader.join(1)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
        return _reason(process.returncode, said.decode("utf-8", "replace"))

    def _remember(self, device: Device) -> None:
        if device.running is not None:
            data = {"at": device.at, "running": feed.pack(device.running), "tokens": device.tokens}
            self.history.set_pref(f"device:{device.name}", json.dumps(data))

    def merged(self, here: Running, now: float) -> Running:
        return merge(here, [(d.name, d.running, d.note(now)) for d in self.known.values()], now)

    def tokens(self) -> list[tuple]:
        return [row for device in self.known.values() for row in device.tokens]
