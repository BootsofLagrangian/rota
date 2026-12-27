"""The user's other machines, whose calls and tokens the board adds to its own. Registered by name with
`rota devices add NAME`, where NAME is what `ssh NAME` takes; nothing is looked for by itself."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace

from ..domain.running import CALLS_WINDOW_S, DAY_S, FRESH_S, Running, merge
from . import feed

NAME = re.compile(r"[A-Za-z0-9][\w.@-]{0,99}")  # never an option of ssh
STALE_S = 90  # a device says something every 30 seconds
RETRY_S = (5, 15, 60, 300)
REGISTRY_S = 10  # how often an open board looks for devices that were added or removed
LINE_MAX = 2 << 20  # bytes; the longest line of a busy machine has 0.1 MB
# A shell without a login does not know ~/.local/bin on every system.
REMOTE = 'PATH="$HOME/.local/bin:$PATH" exec rota feed'
SSH = ("ssh", "-T", "-C", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
SSH += ("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "--")


@dataclass(frozen=True)
class Said:
    """What a device told, all of one moment. It is replaced as a whole: a reader in another thread sees either all of
    it or what was there before."""

    running: Running
    tokens: tuple = ()  # rows of the token table; those of the last answer that had them
    at: float = 0.0  # when it came
    taken: float = 0.0  # and when it was taken, by the clock of the device
    who: str = ""  # an id of the machine: two names can lead to one
    connection: int = 0  # the how many-th that gave counts; 0 when this was only remembered


@dataclass
class Device:
    """One registered device. Only the thread of its connection changes it."""

    name: str
    added: str = ""  # which registration this is, "" for none
    said: Said | None = None
    trouble: str = "connecting"  # why nothing newer comes, "" while it does
    heard: int = 0  # answers with counts on this connection
    _news: dict[str, tuple] = field(default_factory=dict)  # id of a new call → (when it was told, its line)

    def now(self, now: float) -> tuple[Running | None, str]:
        """Its counts, as far as they still belong to the week, and what a reader has to know about their age; ""
        when they are of this moment."""
        said, trouble = self.said, self.trouble
        if said is None:
            return None, trouble or "connecting"
        age = max(0.0, now - said.at)
        if said.connection and not trouble and age < STALE_S:
            return said.running, ""
        minutes = int(age // 60)
        ago = f"{minutes}m"
        if minutes >= 60:
            ago = f"{minutes // 60}h" if minutes < 48 * 60 else f"{minutes // 1440}d"
        running = said.running if age < CALLS_WINDOW_S else None
        if running is not None and age >= DAY_S:
            running = replace(running, tally=replace(running.tally, recent=frozenset()))
        return running, f"{ago} ago"

    def take(self, line: bytes, now: float) -> bool | None:
        """One line of its feed. None when it only shows that the first reading goes on; True when it had tokens:
        then all of its counts are of one moment. The first counts of a connection always have them."""
        data = json.loads(line)
        if not isinstance(data, dict) or data.get("v") != feed.VERSION:
            raise ValueError("needs the same rota")
        if "running" not in data:
            return None
        running, taken, who = (
            feed.unpack(data["running"]),
            feed.amount(data["at"], 1e11),
            feed.text(data["who"]),
        )
        whole = "tokens" in data or not self.heard
        tokens = tuple(feed.tokens(data["tokens"])) if whole else self.said.tokens
        if self.heard:  # calls from before this connection are no news
            self._news |= {key: (now, pair) for key, pair in running.tally.fresh}
        self._news = {key: row for key, row in self._news.items() if now - row[0] < FRESH_S}
        fresh = tuple((key, pair) for key, (_, pair) in self._news.items())
        running = replace(running, tally=replace(running.tally, fresh=fresh))
        connection = (self.said.connection if self.said else 0) + (not self.heard)
        self.said = Said(running, tokens, now, taken, who, connection)
        self.heard, self.trouble = self.heard + 1, ""
        return whole


def _reason(code: int | None, said: str) -> str:
    said = said.lower()
    if "permission denied" in said or "host key" in said:
        return "ssh refused the login"
    if code == 127 or "not found" in said:
        return "no rota there"
    if "invalid choice" in said or "unrecognized" in said:
        return "needs a newer rota"
    return "cannot connect" if code == 255 else "feed ended"


def _end(processes) -> None:
    """Let them go: ask, and after a second insist."""
    for process in processes:
        try:
            process.stdin.close()
        except OSError:
            pass
        process.terminate()
    until = time.monotonic() + 1
    for process in processes:
        try:
            process.wait(max(0.01, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class Devices:
    """Keeps a connection to each registered device, in a thread of its own. What they said last is kept in the
    history, so that a board starts with it and a machine that is off keeps its share."""

    def __init__(self, history, command=lambda name: [*SSH, name, REMOTE]):
        self.history, self.command = history, command
        self.known: dict[str, Device] = {}  # replaced as a whole, never changed: other threads go through it
        self._left: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self._open: dict[str, tuple[subprocess.Popen, list[float]]] = {}  # with the time of its last line
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def __bool__(self) -> bool:
        return bool(self.known)

    # ── the registry ──
    def start(self) -> None:
        try:
            self.sync()
        except sqlite3.Error:
            pass  # busy: the board opens all the same, and asks again in a moment
        threading.Thread(target=self._watch, name="devices", daemon=True).start()

    def sync(self) -> None:
        """Follow the registry: another terminal may have added or removed a device."""
        names = {n: added for n, added in self.history.devices().items() if NAME.fullmatch(n)}
        gone = [
            n
            for n, (_, worker) in self._left.items()
            if names.get(n) != self.known[n].added or not worker.is_alive()
        ]
        new = [n for n in names if n in gone or n not in self._left]
        if not gone and not new:
            return
        self.known = {
            n: self._remembered(n, added) if n in new else self.known[n] for n, added in names.items()
        }
        for name in gone:
            self._left.pop(name)[0].set()
            with self._lock:
                process = self._open.get(name)
            if process:
                _end([process[0]])
        for name in new:
            self.follow(self.known[name])

    def follow(self, device: Device) -> None:
        left = threading.Event()
        worker = threading.Thread(target=self._keep, args=(device, left), daemon=True)
        self._left[device.name] = left, worker
        worker.start()

    def _remembered(self, name: str, added: str) -> Device:
        device = Device(name, added)
        try:
            data = json.loads(self.history.device_data(name))
            running, tokens = feed.unpack(data["running"]), tuple(feed.tokens(data["tokens"]))
            at, taken = feed.amount(data["heard"], 1e11), feed.amount(data["at"], 1e11)
            device.said = Said(running, tokens, at, taken, feed.text(data["who"]))
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            pass
        return device

    def _remember(self, device: Device) -> None:
        said = device.said
        old = {key for key, _ in said.running.tally.fresh}  # no news for the next board
        data = {"running": feed.pack(said.running, old), "tokens": said.tokens}
        data |= {"at": said.taken, "heard": said.at, "who": said.who}
        try:
            self.history.remember_device(device.name, device.added, said.taken, json.dumps(data))
        except sqlite3.Error:
            pass  # busy: there is another one in a minute

    def _registered(self, device: Device) -> bool:
        try:
            return self.history.devices().get(device.name) == device.added
        except sqlite3.Error:
            return True  # busy: asked again before the next connection

    # ── the connections ──
    def ask(self, name: str) -> Device:
        """The first answer of a machine that need not be registered. Why there is none is its `trouble`."""
        device = Device(name)
        threading.Thread(target=self._watch, args=(False,), daemon=True).start()
        try:
            device.trouble = self._listen(device, threading.Event(), once=True)
        finally:
            self.stop()
        return device

    def stop(self) -> None:
        """Leaves no connection behind, and takes two or three seconds at most."""
        self._stop.set()
        workers = [*self._left.values()]
        for left, _ in workers:
            left.set()
        with self._lock:
            processes = [process for process, _ in self._open.values()]
        _end(processes)
        until = time.monotonic() + 2
        for _, worker in workers:
            worker.join(max(0.0, until - time.monotonic()))

    def _watch(self, follow: bool = True) -> None:
        """End a connection on which nothing comes any more: ssh only notices when the machine is gone."""
        synced = time.monotonic()
        while not self._stop.wait(1):
            now = time.monotonic()
            with self._lock:
                silent = [process for process, spoke in self._open.values() if now - spoke[0] > STALE_S]
            _end(silent)
            if follow and now - synced >= REGISTRY_S:
                synced = now
                try:
                    self.sync()
                except Exception:  # the history is busy: later
                    continue

    def _keep(self, device: Device, left: threading.Event) -> None:
        tries = 0
        while not (self._stop.is_set() or left.is_set()) and self._registered(device):
            device.heard = 0
            device.trouble = self._listen(device, left) or "feed ended"
            tries = 0 if device.heard else tries + 1
            left.wait(RETRY_S[min(tries, len(RETRY_S) - 1)])

    def _listen(self, device: Device, left: threading.Event, once: bool = False) -> str:
        """Follow one connection to its end, or `once` to the first counts, and say why it ended."""
        pipe = subprocess.PIPE
        try:
            process = subprocess.Popen(self.command(device.name), stdin=pipe, stdout=pipe, stderr=pipe)
        except OSError:
            return "no ssh here"
        began, said = time.monotonic(), bytearray()
        spoke = [began]
        with self._lock:
            self._open[device.name] = process, spoke

        def drain() -> None:
            with process.stderr as errors:
                while part := errors.read1(65536):
                    said.extend(part)
                    del said[:-4096]

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        why = ""
        try:
            while not (self._stop.is_set() or left.is_set()) and (line := process.stdout.readline(LINE_MAX)):
                if not line.endswith(b"\n"):
                    break  # cut off in the middle, or no line at all
                whole = device.take(line, time.time())
                if whole is not None:
                    spoke[0] = time.monotonic()
                elif not device.heard:  # it still reads, which has an end
                    spoke[0] = min(time.monotonic(), began + feed.INDEX_S)
                if once and device.heard:
                    return ""
                if whole and not left.is_set():
                    self._remember(device)
            else:
                line = b""
            if len(line) >= LINE_MAX:
                why = "sent something else"
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            why = "needs the same rota" if "same rota" in str(exc) else "sent something else"
        finally:
            _end([process])
            with self._lock:
                if self._open.get(device.name, (None,))[0] is process:  # not that of a device added again
                    del self._open[device.name]
            process.stdout.close()
            reader.join(
                1
            )  # a shared connection of ssh can keep the other end open: then it goes on by itself
        return why or _reason(process.returncode, said.decode("utf-8", "replace"))

    # ── what they say ──
    def merged(self, here: Running, now: float) -> Running:
        known = self.known.values()
        return merge(here, [(d.name, *d.now(now)) for d in known], now) if known else here

    def tokens(self) -> list[tuple]:
        return [row for d in self.known.values() if (said := d.said) is not None for row in said.tokens]
