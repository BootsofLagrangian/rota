"""The user's other machines, whose calls and tokens the board adds to its own. Registered by name with
`rota devices add NAME`, where NAME is what `ssh NAME` takes; nothing is looked for by itself."""

from __future__ import annotations

import json
import os
import queue
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace

from ..domain.running import CALLS_WINDOW_S, FRESH_S, Running, merge
from ..system.machine import ID
from . import feed

NAME = re.compile(r"[A-Za-z0-9][\w.@-]{0,99}")  # never an option of ssh
STALE_S = 90  # a device says something every 30 seconds
RETRY_S = (5, 15, 60, 300)
REGISTRY_S = 3  # how often an open board looks for devices that were added or removed; it draws every five
PASSING = {"", "connecting", "feed ended", "cannot connect"}  # troubles that end without the user
WAKE_S = 0.5  # how often a silent connection is looked at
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
    place: int = 0  # among all snapshots of that machine
    connection: int = 0  # the how many-th that gave counts; 0 when this was only remembered


@dataclass
class Device:
    """One registered device. Only the thread of its connection changes it."""

    name: str
    added: str = ""  # which registration this is, "" for none
    who: str = (
        ""  # the id of the machine: two names can lead to one, and one name to another machine some day
    )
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
        why = "" if trouble in PASSING else f" · {trouble}"
        return said.running if age < CALLS_WINDOW_S else None, f"{ago} ago{why}"

    def take(self, line: bytes, now: float) -> bool | None:
        """One line of its feed. None when it only shows that the first reading goes on; True when it had tokens:
        then all of its counts are of one moment. The first counts of a connection always have them."""
        data = json.loads(line)
        if not isinstance(data, dict) or data.get("v") != feed.VERSION:
            raise ValueError("needs the same rota")
        if "running" not in data:
            return None
        who, (generation, number) = data["who"], data["at"]
        if not isinstance(who, str) or not ID.fullmatch(who):
            raise ValueError("no machine")
        if self.who and who != self.who:
            raise ValueError("another machine")
        place = feed.count(generation, 2**20) << 40 | feed.count(number, 2**40 - 1)
        running = feed.unpack(data["running"])
        whole = "tokens" in data or not self.heard
        tokens = tuple(feed.tokens(data["tokens"])) if whole else self.said.tokens
        if self.heard:  # calls from before this connection are no news
            self._news |= {key: (now, pair) for key, pair in running.tally.fresh}
        news = [(key, row) for key, row in self._news.items() if now - row[0] < FRESH_S]
        self._news = dict(news[-feed.LIST_MAX :])
        fresh = tuple((key, pair) for key, (_, pair) in self._news.items())
        running = replace(running, tally=replace(running.tally, fresh=fresh))
        connection = (self.said.connection if self.said else 0) + (not self.heard)
        self.who = who
        self.said = Said(running, tokens, now, place, connection)
        self.heard, self.trouble = self.heard + 1, ""
        return whole


def saved(said: Said, whole: bool = True) -> dict[str, tuple[int, str]]:
    """Its parts as they are kept in the history, each with its place; the tokens only when they are `whole`, that is,
    of this place. The calls that were news here are none later."""
    old = {key for key, _ in said.running.tally.fresh}
    parts = {"counts": json.dumps({"running": feed.pack(said.running, old), "heard": said.at})}
    if whole:
        parts["tokens"] = json.dumps(said.tokens)
    return {part: (said.place, data) for part, data in parts.items()}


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
        self._open: set[subprocess.Popen] = set()
        # What a busy history did not take: (name, registration) → the parts as they were, each with its place.
        self._unsaved: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}
        self._lock, self._saving = threading.Lock(), threading.Lock()
        self._stop = threading.Event()

    def __bool__(self) -> bool:
        return bool(self.known)

    # ── the registry ──
    def start(self) -> None:
        try:
            self.sync()
        except sqlite3.Error:
            pass  # busy: the board opens all the same, and asks again in a moment
        threading.Thread(target=self._follow, name="devices", daemon=True).start()

    def _follow(self) -> None:
        while not self._stop.wait(REGISTRY_S):
            try:
                self.sync()
                self._save()
            except Exception:  # the history is busy: later
                continue

    def sync(self) -> None:
        """Follow the registry: another terminal may have added, removed or replaced a device."""
        names = {n: row for n, row in self.history.devices().items() if NAME.fullmatch(n)}
        gone = [
            n
            for n, (_, worker) in self._left.items()
            if n not in names or names[n][0] != self.known[n].added or not worker.is_alive()
        ]
        new = [n for n in names if n in gone or n not in self._left]
        if not gone and not new:
            return
        self.known = {n: self.remembered(n, *row) if n in new else self.known[n] for n, row in names.items()}
        for name in gone:
            self._left.pop(name)[0].set()
        for name in new:
            left = threading.Event()
            worker = threading.Thread(target=self._keep, args=(self.known[name], left), daemon=True)
            self._left[name] = left, worker
            worker.start()

    def remembered(self, name: str, added: str, who: str) -> Device:
        device = Device(name, added, who)
        try:
            counts, tokens = (json.loads(part) for part in self.history.device_data(name, added))
            running, at = feed.unpack(counts["running"]), feed.amount(counts["heard"], 1e11)
            device.said = Said(running, tuple(feed.tokens(tokens)), at)
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            pass
        return device

    def _remember(self, device: Device, whole: bool) -> None:
        """Keep what it said last, `whole` with its tokens. Later when the history is busy, also when the connection is
        gone by then."""
        with self._saving:
            self._unsaved.setdefault((device.name, device.added), {}).update(saved(device.said, whole))
        self._save()

    def _save(self) -> None:
        with self._saving:
            for (name, added), parts in [*self._unsaved.items()]:
                try:
                    self.history.remember_device(name, added, parts)
                except sqlite3.Error:
                    return
                del self._unsaved[name, added]

    def _registered(self, device: Device) -> bool:
        try:
            return self.history.devices().get(device.name, ("",))[0] == device.added
        except sqlite3.Error:
            return True  # busy: asked again before the next connection

    # ── the connections ──
    def ask(self, name: str) -> Device:
        """The first answer of a machine that need not be registered. Why there is none is its `trouble`."""
        device = Device(name)
        device.trouble = self._listen(device, threading.Event(), once=True)
        return device

    def stop(self) -> None:
        """Leaves no connection behind, and takes three or four seconds at most."""
        self._stop.set()
        workers = [*self._left.values()]
        for left, _ in workers:
            left.set()
        with self._lock:
            processes = [*self._open]
        _end(processes)
        until = time.monotonic() + 2
        for _, worker in workers:
            worker.join(max(0.0, until - time.monotonic()))
        if self._unsaved:  # the last chance; a history that is still busy does not hold the end up
            last = threading.Thread(target=self._save, daemon=True)
            last.start()
            last.join(1)

    def _keep(self, device: Device, left: threading.Event) -> None:
        tries = 0
        while not (self._stop.is_set() or left.is_set()) and self._registered(device):
            device.heard = 0
            device.trouble = self._listen(device, left) or "feed ended"
            tries = 0 if device.heard else tries + 1
            left.wait(RETRY_S[min(tries, len(RETRY_S) - 1)])

    def _listen(self, device: Device, left: threading.Event, once: bool = False) -> str:
        """Follow one connection to its end, or `once` to the first counts, and say why it ended. Nothing here waits
        for an end that may not come: a helper of ssh can keep the pipes open when ssh itself is gone."""
        pipe = subprocess.PIPE
        try:
            process = subprocess.Popen(
                self.command(device.name), stdin=pipe, stdout=pipe, stderr=pipe, bufsize=0
            )
        except OSError:
            return "no ssh here"
        with self._lock:
            self._open.add(process)
        parts, errors, done, unsaved = queue.Queue(64), bytearray(), threading.Event(), False
        for stream in (process.stdout, process.stderr):
            threading.Thread(
                target=self._read, args=(stream, stream is process.stdout, parts, done), daemon=True
            ).start()
        try:
            for line in self._lines(parts, errors, device, left):
                whole = device.take(line, time.time())
                if whole is None:
                    continue
                if once:
                    return ""
                unsaved = not whole
                if whole:
                    self._remember(device, True)
            if not (self._stop.is_set() or left.is_set()):
                try:
                    process.wait(0.5)  # its own end says more than ours
                except subprocess.TimeoutExpired:
                    pass
            _end([process])
            until = time.monotonic() + 0.5  # what it said about its end
            while (rest := until - time.monotonic()) > 0 and self._part(parts, errors, rest) != "said":
                pass
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            known = [why for why in ("needs the same rota", "another machine") if why in str(exc)]
            return known[0] if known else "sent something else"
        finally:
            done.set()
            _end([process])
            with self._lock:
                self._open.discard(process)
            if unsaved:
                self._remember(device, False)
        return _reason(process.returncode, errors.decode("utf-8", "replace"))

    @staticmethod
    def _read(stream, is_output: bool, parts: queue.Queue, done: threading.Event) -> None:
        """One pipe, in a thread of its own: Windows cannot wait for a pipe with a deadline. When a helper keeps the
        other end open, only this thread stays until that one ends."""
        with stream:
            part = b"-"
            while part and not done.is_set():
                try:
                    part = os.read(stream.fileno(), 65536)
                except OSError:
                    part = b""
                while not done.is_set():
                    try:
                        parts.put((is_output, part), timeout=1)
                        break
                    except queue.Full:
                        continue

    @staticmethod
    def _part(parts: queue.Queue, errors: bytearray, wait: float) -> bytes | str:
        """What came on the output, b"" at its end; "" when there was nothing, and "said" at the end of the errors,
        which are kept aside."""
        try:
            is_output, part = parts.get(timeout=wait)
        except queue.Empty:
            return ""
        if is_output:
            return part
        errors += part
        del errors[:-4096]
        return "" if part else "said"

    def _lines(self, parts: queue.Queue, errors: bytearray, device: Device, left: threading.Event):
        """Whole lines, until the end of the output or of our interest, or until no counts came for too long. A
        line without counts is a sign of life only while the first reading goes on, which has an end."""
        began = spoke = time.monotonic()
        rest = bytearray()
        while not (self._stop.is_set() or left.is_set()) and time.monotonic() - spoke < STALE_S:
            part = self._part(parts, errors, WAKE_S)
            if isinstance(part, str):
                continue
            if not part:
                return
            rest += part
            *lines, last = rest.split(b"\n")
            if max(map(len, (*lines, last))) > LINE_MAX:
                raise ValueError("no line")
            rest = bytearray(last)
            for line in lines:
                before = device.heard
                yield bytes(line)
                if device.heard > before:
                    spoke = time.monotonic()
                elif not before:
                    spoke = min(time.monotonic(), began + feed.INDEX_S)

    # ── what they say ──
    def merged(self, here: Running, now: float) -> Running:
        known = self.known.values()
        return merge(here, [(d.name, *d.now(now)) for d in known], now) if known else here

    def tokens(self) -> list[tuple]:
        return [row for d in self.known.values() if (said := d.said) is not None for row in said.tokens]
