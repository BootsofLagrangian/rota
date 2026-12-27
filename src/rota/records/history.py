from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from filelock import FileLock

from ..domain.models import Account
from ..system.machine import new_id

RESET_DROP = 5.0  # points a window must fall back by to count as a reset
RESET_MARGIN = 300.0  # seconds before the advertised reset time: earlier than this is off-schedule
RESET_KEEP = 30 * 86400  # how long off-schedule reset events are retained
CALLS_KEEP = 30 * 86400
SESSION_LAG_S = 15  # a session begins at most this long after its process


class History:
    """Only normalized measurements and hashed identities; never auth tokens."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "history.sqlite3"
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        # One long-lived connection: opening/closing per call forced a WAL checkpoint + fsync on every close,
        # which dominated start-up time. Access is serialized with a lock so collector threads can share it.
        self._lock = threading.Lock()
        with self.setup():
            self._db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._create()

        self._noted_calls: set[tuple] = set()
        self._backfill_resets()

    def setup(self) -> FileLock:
        """Hold this while creating or changing tables: a board and a feed can start at the same moment."""
        return FileLock(str(self.path.with_name("setup.lock")), timeout=600)

    def _create(self) -> None:
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samples (
                    account TEXT, window TEXT, observed REAL, used REAL, reset REAL,
                    PRIMARY KEY (account, window, observed));
                CREATE TABLE IF NOT EXISTS switches (provider TEXT PRIMARY KEY, at REAL);
                CREATE TABLE IF NOT EXISTS resets (
                    account TEXT, window TEXT, at REAL, scheduled REAL, used_before REAL,
                    PRIMARY KEY (account, window, at));
                CREATE TABLE IF NOT EXISTS calls (
                    key TEXT PRIMARY KEY, at REAL, caller TEXT, callee TEXT, caller_session TEXT, callee_session TEXT);
                CREATE TABLE IF NOT EXISTS started (
                    callee_session TEXT PRIMARY KEY, at REAL, caller TEXT, callee TEXT, caller_session TEXT,
                    own INTEGER, command TEXT);
                CREATE TABLE IF NOT EXISTS devices (
                    name TEXT PRIMARY KEY, added TEXT, who TEXT UNIQUE,
                    counts_at INTEGER, counts TEXT, tokens_at INTEGER, tokens TEXT);
                CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK (id = 1), saved_at REAL, data TEXT);
                CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT);
            """)

    def _backfill_resets(self):
        """First start after the resets table was added: derive the events from the retained samples so a
        cycle that already began with an off-schedule reset is marked right away."""
        with self.connect() as db:
            if db.execute("SELECT 1 FROM resets LIMIT 1").fetchone():
                return
            prev = {}
            for account, window, observed, used, reset in db.execute(
                "SELECT account, window, observed, used, reset FROM samples ORDER BY account, window, observed"
            ).fetchall():
                last = prev.get((account, window))
                if last is not None:
                    self._note_early_reset(db, account, window, observed, used, last)
                prev[(account, window)] = (observed, used, reset)

    @contextmanager
    def connect(self):
        """Yield the shared connection inside a transaction (commit on success, rollback on error)."""
        with self._lock, self._db:
            yield self._db

    def close(self):
        with self._lock:
            self._db.close()

    def record(self, accounts: list[Account], now: float):
        with self.connect() as db:
            for account in accounts:
                if not account.fresh(now):
                    continue
                for window in account.windows:
                    if window.used is None:
                        continue
                    prev = db.execute(
                        "SELECT observed, used, reset FROM samples WHERE account=? AND window=? "
                        "ORDER BY observed DESC LIMIT 1",
                        (account.key, window.key),
                    ).fetchone()
                    if prev is not None:
                        self._note_early_reset(
                            db, account.key, window.key, account.observed_at, window.used, prev
                        )
                    if window.resets_at is None or window.resets_at <= now:
                        continue
                    # aswap reports rounded age; deduplicate timestamp jitter on unchanged readings.
                    if prev and abs(account.observed_at - prev[0]) < 2:
                        continue
                    db.execute(
                        "INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?, ?)",
                        (account.key, window.key, account.observed_at, window.used, window.resets_at),
                    )
            db.execute("DELETE FROM samples WHERE observed < ?", (now - 7 * 86400,))
            db.execute("DELETE FROM resets WHERE at < ?", (now - RESET_KEEP,))
        self.forget_old_calls(now)

    def forget_old_calls(self, now: float) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM calls WHERE at < ?", (now - CALLS_KEEP,))
            db.execute("DELETE FROM started WHERE at < ?", (now - CALLS_KEEP,))

    @staticmethod
    def _note_early_reset(db, account: str, window: str, observed: float, used: float, prev) -> None:
        """A window whose usage fell back before its advertised reset time was reset off-schedule (a provider
        clearing limits after an incident, a reset coupon, a plan change). Keep the event: the card marks the
        cycle it started and account details say when it was due."""
        prev_observed, prev_used, prev_reset = prev
        if not (
            prev_used >= RESET_DROP
            and used <= prev_used - RESET_DROP
            and observed < prev_reset - RESET_MARGIN
        ):
            return
        # A window that comes back without a reset time writes no new sample, so the same drop would be seen
        # again on every poll: one event per drop.
        if db.execute(
            "SELECT 1 FROM resets WHERE account=? AND window=? AND at > ?", (account, window, prev_observed)
        ).fetchone():
            return
        db.execute(
            "INSERT OR IGNORE INTO resets VALUES (?, ?, ?, ?, ?)",
            (account, window, observed, prev_reset, prev_used),
        )

    def note_calls(self, calls) -> None:
        """Remember agents started by another agent: (key, time, caller, callee, their sessions). A key is one
        process, so a call counts once however often, and from however many boards, it is seen. A session that was
        not open yet at the first look is filled in later."""
        new = [
            c for c in calls if (c[0], *c[2:]) not in self._noted_calls
        ]  # its time varies a little per look
        if not new:
            return
        with self.connect() as db:
            db.executemany(
                "INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "caller_session = coalesce(nullif(caller_session, ''), excluded.caller_session), "
                "callee_session = coalesce(nullif(callee_session, ''), excluded.callee_session)",
                new,
            )
        self._noted_calls.update((c[0], *c[2:]) for c in new)

    def note_started(self, rows, version: tuple[int, int] | None = None) -> bool:
        """Remember sessions that a command or another session started: (session, time, caller or "" when it is
        not known, callee, caller's session, whether it is a subagent, mark of the command that started it). False,
        and nothing is stored, when anybody has written since `version`: it may have used a command."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if version is not None and self._version(db) != version:
                return False
            db.executemany("INSERT OR IGNORE INTO started VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        return True

    def started_sessions(self) -> set[str]:
        with self.connect() as db:
            return {session for (session,) in db.execute("SELECT callee_session FROM started")}

    def used_commands(self) -> list[str]:
        with self.connect() as db:
            return [command for (command,) in db.execute("SELECT command FROM started WHERE command != ''")]

    def calls_since(self, since: float) -> list[tuple[str, str, str, str]]:
        return [row[1:5] for row in self.dated_calls(since)]

    def dated_calls(self, since: float) -> list[tuple[float, str, str, str, str, str]]:
        """(time, caller, callee, their sessions, an id that stays) of every call seen as a process, then of the sessions that only left a
        record; their caller may be "". A process that was gone before its session was known is the session of the
        same CLI that began right after it. A subagent runs inside a process, so it is always a call of its own."""
        with self.connect() as db:
            calls = db.execute(
                "SELECT at, caller, callee, caller_session, callee_session, key FROM calls WHERE at >= ? ORDER BY at",
                (since,),
            ).fetchall()
            started = db.execute(
                "SELECT at, caller, callee, caller_session, callee_session, own FROM started WHERE at >= ? "
                "ORDER BY at",
                (since,),
            ).fetchall()
        seen = {row[4] for row in calls}
        nameless = [i for i, row in enumerate(calls) if not row[4]]
        out = list(calls)
        for at, caller, callee, caller_session, session, own in started:
            if not own and session in seen:
                continue
            same = None
            if not own:
                same = next(
                    (
                        i
                        for i in nameless
                        if calls[i][2] == callee
                        and -1 <= at - calls[i][0] <= SESSION_LAG_S
                        and caller in ("", calls[i][1])
                        and (not caller_session or calls[i][3] in ("", caller_session))
                    ),
                    None,
                )
            if same is None:
                out.append((at, caller, callee, caller_session, session, session))
            else:
                nameless.remove(same)
                out[same] = (*out[same][:3], out[same][3] or caller_session, session, out[same][5])
        return out

    def note_reset(self, account: str, window: str, at: float, scheduled: float, used_before: float):
        """Record an off-schedule reset directly (demo seeding, imports)."""
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO resets VALUES (?, ?, ?, ?, ?)",
                (account, window, at, scheduled, used_before),
            )

    def early_reset(self, account: str, window: str, now: float) -> tuple[float, float, float] | None:
        """The latest off-schedule reset of this window within the retention period: (at, scheduled, used_before)."""
        with self.connect() as db:
            row = db.execute(
                "SELECT at, scheduled, used_before FROM resets WHERE account=? AND window=? AND at >= ? "
                "ORDER BY at DESC LIMIT 1",
                (account, window, now - RESET_KEEP),
            ).fetchone()
        return tuple(row) if row else None

    def bulk(self, rows: list[tuple[str, str, float, float, float]]):
        """Insert many (account, window, observed, used, reset) rows at once (demo seeding, imports)."""
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?, ?)", rows)

    def recent(self, since: float) -> list[tuple[str, str, float, float, float]]:
        """Every retained sample since `since`, ordered for per-window delta scans."""
        with self.connect() as db:
            return db.execute(
                "SELECT account, window, observed, used, reset FROM samples WHERE observed >= ? "
                "ORDER BY account, window, observed",
                (since,),
            ).fetchall()

    def save_snapshot(self, states, now: float):
        """Keep the last good board so the next start paints instantly (identities/usage only, no secrets)."""
        payload = json.dumps([asdict(s) for s in states], ensure_ascii=False)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO snapshot VALUES (1, ?, ?)", (now, payload))

    def load_snapshot(self):
        """(saved_at, states) from the previous run, or None."""
        from ..domain.models import state_from_dict

        with self.connect() as db:
            row = db.execute("SELECT saved_at, data FROM snapshot WHERE id = 1").fetchone()
        if not row:
            return None
        try:
            return row[0], [state_from_dict(s) for s in json.loads(row[1])]
        except (ValueError, TypeError, KeyError):
            return None

    def samples(self, account: str, window: str, now: float) -> list[tuple[float, float, float]]:
        with self.connect() as db:
            return db.execute(
                "SELECT observed, used, reset FROM samples WHERE account=? AND window=? "
                "AND observed >= ? ORDER BY observed",
                (account, window, now - 7200),
            ).fetchall()

    def samples_map(
        self, now: float, window_s: float = 7200
    ) -> dict[tuple[str, str], list[tuple[float, float, float]]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT account, window, observed, used, reset FROM samples "
                "WHERE observed >= ? ORDER BY observed ASC",
                (now - window_s,),
            ).fetchall()
        out: dict[tuple[str, str], list[tuple[float, float, float]]] = {}
        for account, window, observed, used, reset in rows:
            out.setdefault((account, window), []).append((observed, used, reset))
        return out

    def last_switch(self, provider: str) -> float:
        with self.connect() as db:
            row = db.execute("SELECT at FROM switches WHERE provider=?", (provider,)).fetchone()
            return row[0] if row else 0

    def mark_switch(self, provider: str, now: float):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO switches VALUES (?, ?)", (provider, now))

    # ── what another process may have done meanwhile ──
    @staticmethod
    def _version(db) -> tuple[int, int]:
        """Of the writes of other processes, and of those of this one, which has several threads."""
        return db.execute("PRAGMA data_version").fetchone()[0], db.total_changes

    def changes(self) -> tuple[int, int]:
        """Something else after anybody has written."""
        with self.connect() as db:
            return self._version(db)

    def own_id(self) -> str:
        """A random id of this history: one that begins anew has another."""
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO prefs VALUES ('history', ?)", (new_id(),))
            return db.execute("SELECT value FROM prefs WHERE key = 'history'").fetchone()[0]

    def stamp(self, version: tuple[int, int] | None) -> int | None:
        """The place of a snapshot in the order of all snapshots of this history. No clock is asked, since those are
        set back. None when anybody has written since `version`, so that what was read since then is not
        the state that would get this number."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if version is not None and self._version(db) != version:
                return None
            db.execute("INSERT OR IGNORE INTO prefs VALUES ('snapshots', '0')")
            db.execute("UPDATE prefs SET value = value + 1 WHERE key = 'snapshots'")
            return int(db.execute("SELECT value FROM prefs WHERE key = 'snapshots'").fetchone()[0])

    # ── other machines: a row is a registered one ──
    def devices(self) -> dict[str, tuple[str, str]]:
        """Name → (an id of the registration, the id of the machine). A device that was removed and added again, or
        whose name leads to another machine, has another registration."""
        with self.connect() as db:
            rows = db.execute("SELECT name, added, who FROM devices ORDER BY rowid").fetchall()
        return {name: (added, who) for name, added, who in rows}

    def register_device(
        self, name: str, who: str, parts: dict[str, tuple[int, str]], before: str = ""
    ) -> str:
        """Register the machine `who` under this name together with its first answer, or say why not. All in one
        transaction: two commands at the same time cannot register one machine twice. `before` is the registration
        that the name had when the machine was asked."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            twin = db.execute("SELECT name FROM devices WHERE who = ? AND name != ?", (who, name)).fetchone()
            if twin:
                return f"is the same machine as {twin[0]}"
            row = db.execute("SELECT added, who FROM devices WHERE name = ?", (name,)).fetchone()
            if row is None and before:
                return "was removed meanwhile"
            if row is not None and row[0] != before:  # another command was faster: its answer stays
                return "" if row[1] == who else "was registered meanwhile for another machine"
            if row is None or row[1] != who:
                db.execute(
                    "INSERT OR REPLACE INTO devices VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, new_id(), who, *parts["counts"], *parts["tokens"]),
                )
            else:
                self._remember_device(db, name, row[0], parts)
        return ""

    @staticmethod
    def _remember_device(db, name: str, added: str, parts: dict[str, tuple[int, str]]) -> None:
        for part, (at, data) in parts.items():
            assert part in {"counts", "tokens"}
            db.execute(
                f"UPDATE devices SET {part}_at = ?, {part} = ? WHERE name = ? AND added = ? AND {part}_at < ?",
                (at, data, name, added, at),
            )

    def remember_device(self, name: str, added: str, parts: dict[str, tuple[int, str]]) -> None:
        """What it said last: "counts" and "tokens", each with its place among the snapshots of that machine. Not when
        the device was removed or replaced meanwhile, nor over what is later: another board may have got that."""
        with self.connect() as db:
            self._remember_device(db, name, added, parts)

    def remove_device(self, name: str) -> bool:
        with self.connect() as db:
            return db.execute("DELETE FROM devices WHERE name = ?", (name,)).rowcount > 0

    def device_data(self, name: str, added: str) -> tuple[str, str]:
        """(counts, tokens) that this registration told last."""
        with self.connect() as db:
            row = db.execute(
                "SELECT counts, tokens FROM devices WHERE name = ? AND added = ?", (name, added)
            ).fetchone()
        return row or ("", "")

    def get_pref(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM prefs WHERE key=?", (key,)).fetchone()
        return row[0] if row is not None else default

    def set_pref(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO prefs VALUES (?, ?)", (key, value))
