"""Token ledger: what this week's work would have cost at API rates.

Claude Code (~/.claude/projects/**/*.jsonl) and Codex (~/.codex/sessions/**/*.jsonl) keep per-message token usage
in their local transcripts. The ledger tails those files incrementally (byte offsets are remembered per file), sums
tokens per provider/model/hour into SQLite, and prices them with the public per-token API rates. Nothing leaves the
machine and no transcript text is stored — only token counts.
"""

from __future__ import annotations

import json
import os
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .prices import BUILTIN as PRICES  # noqa: F401  (kept for backwards compatibility)
from .prices import PriceBook

_BUILTIN_BOOK = PriceBook.load(None)


def price_for(model: str):
    return _BUILTIN_BOOK.rates_for(model)


def cost_usd(model: str, input_tokens, output_tokens, cache_read=0.0, cache_write_5m=0.0, cache_write_1h=0.0):
    return _BUILTIN_BOOK.cost(model, input_tokens, output_tokens, cache_read, cache_write_5m, cache_write_1h)


ROOTS = {
    "claude": Path.home() / ".claude" / "projects",
    "codex": Path.home() / ".codex" / "sessions",
    "agy": Path.home() / ".gemini" / "antigravity-cli" / "conversations",
}
PATTERNS = {"claude": "*.jsonl", "codex": "*.jsonl", "agy": "*.db"}
RECENT_WINDOW = 48 * 3600  # request-level rows are kept this long (cache-hit, session and stop-work insights)


def _epoch(stamp) -> float | None:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


@dataclass
class Totals:
    input: float = 0.0
    cache_read: float = 0.0
    cache_write_5m: float = 0.0
    cache_write_1h: float = 0.0
    output: float = 0.0

    @property
    def total(self) -> float:
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h + self.output

    def add(self, other: Totals):
        self.input += other.input
        self.cache_read += other.cache_read
        self.cache_write_5m += other.cache_write_5m
        self.cache_write_1h += other.cache_write_1h
        self.output += other.output


def parse_claude(line: bytes, state: dict):
    """(epoch, model, Totals) for one Claude Code transcript line, or None. Dedupes streamed re-writes."""
    if b'"usage"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    message = d.get("message") if isinstance(d, dict) else None
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict) or d.get("type") != "assistant":
        return None
    key = f"{message.get('id')}|{d.get('requestId')}"
    if key == state.get("last_key") or key in state.setdefault("seen", set()):
        return None
    state["seen"].add(key)
    state["last_key"] = key
    at = _epoch(d.get("timestamp"))
    model = str(message.get("model") or "")
    if at is None or not model or model.startswith("<"):
        return None
    creation = usage.get("cache_creation") or {}
    write_1h = float(creation.get("ephemeral_1h_input_tokens") or 0)
    write_total = float(usage.get("cache_creation_input_tokens") or 0)
    totals = Totals(
        input=float(usage.get("input_tokens") or 0),
        cache_read=float(usage.get("cache_read_input_tokens") or 0),
        cache_write_1h=write_1h,
        cache_write_5m=max(0.0, write_total - write_1h),
        output=float(usage.get("output_tokens") or 0),
    )
    return at, model, totals


def _codex_rate_limit_overage(rl: object) -> bool:
    if not isinstance(rl, dict):
        return False
    p1 = rl.get("primary")
    p2 = rl.get("secondary")
    u1 = p1.get("used_percent") if isinstance(p1, dict) else None
    u2 = p2.get("used_percent") if isinstance(p2, dict) else None
    if isinstance(u1, (int, float)) and not isinstance(u1, bool) and u1 >= 100.0:
        return True
    if isinstance(u2, (int, float)) and not isinstance(u2, bool) and u2 >= 100.0:
        return True
    credits = rl.get("credits")
    if p1 is None and p2 is None and isinstance(credits, dict) and credits.get("has_credits") is True:
        return True
    return False


def parse_codex(line: bytes, state: dict):
    """(epoch, model, Totals) for one Codex rollout line, or None. Model comes from the preceding turn_context;
    the session's login (creator_account_id) from its session_meta line is kept in state["account"]."""
    if b'"session_meta"' not in line and b'"turn_context"' not in line and b'"token_count"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    kind = d.get("type")
    payload = d.get("payload")
    if not isinstance(payload, dict):
        return None
    if kind == "session_meta":
        if payload.get("creator_account_id"):
            state["account"] = str(payload["creator_account_id"])
        return None
    if kind == "turn_context":
        if payload.get("model"):
            state["model"] = str(payload["model"])
        if "service_tier" in payload:
            state["service_tier"] = str(payload.get("service_tier") or "")
        return None
    info = payload.get("info") if kind == "event_msg" and payload.get("type") == "token_count" else None
    usage = info.get("last_token_usage") if isinstance(info, dict) else None
    if not isinstance(usage, dict):
        return None
    at = _epoch(d.get("timestamp"))
    if at is None:
        return None
    tot_usage = info.get("total_token_usage")
    tot_val = tot_usage.get("total_tokens") if isinstance(tot_usage, dict) else None
    if tot_val is not None and not isinstance(tot_val, bool):
        dedup_key = f"tot:{tot_val}"
        if dedup_key == state.get("last_key"):
            return None
        state["last_key"] = dedup_key
    model = state.get("model") or "gpt"
    state["last_overage"] = _codex_rate_limit_overage(payload.get("rate_limits"))
    tier = str(state.get("service_tier") or "").lower()
    state["last_mult"] = 2.0 if tier in {"fast", "priority"} else 1.0
    cached = float(usage.get("cached_input_tokens") or 0)
    totals = Totals(
        input=max(
            0.0, float(usage.get("input_tokens") or 0) - cached
        ),  # input_tokens includes the cached part
        cache_read=cached,
        cache_write_5m=float(usage.get("cache_write_input_tokens") or 0),
        output=float(usage.get("output_tokens") or 0),
    )
    return at, model, totals


PARSERS = {"claude": parse_claude, "codex": parse_codex}


@dataclass
class Summary:
    cost: dict[str, float] = field(default_factory=dict)  # provider → USD this period
    generation: dict[str, float] = field(default_factory=dict)  # provider → USD for input/output/cache writes
    cache: dict[str, float] = field(default_factory=dict)  # provider → USD for cache reads (re-read context)
    tokens: dict[str, Totals] = field(default_factory=dict)
    by_model: dict[str, float] = field(default_factory=dict)  # model → USD
    model_tokens: dict[str, Totals] = field(default_factory=dict)
    daily: list[tuple[str, float]] = field(default_factory=list)  # (label, USD) oldest → newest
    daily_split: list[tuple[str, float, float]] = field(default_factory=list)  # (label, generation, cache)
    hourly: list[float] = field(default_factory=lambda: [0.0] * 24)  # USD per local hour
    series: list[tuple[int, float]] = field(default_factory=list)  # (epoch hour, USD) ascending
    events: int = 0

    @property
    def total(self) -> float:
        return sum(self.cost.values())


@dataclass(frozen=True)
class CodexCreditStats:
    """Local Codex token-usage benchmark & overage credit ledger per account."""

    account_mtd: dict[str, tuple[int, float]] = field(
        default_factory=dict
    )  # account_id → (sessions, total_usd)
    model_medians: tuple[tuple[str, float, int], ...] = ()  # (model, median_session_usd, sessions_30d)
    account_overage: dict[str, tuple[int, float]] = field(
        default_factory=dict
    )  # account_id → (overage_sessions, overage_usd)


class _Overtaken(Exception):
    """Another process wrote about the same file first."""


class Ledger:
    def __init__(
        self,
        history,
        roots: dict[str, Path] | None = None,
        max_age_days: int = 35,
        prices: PriceBook | None = None,
    ):
        self.history = history
        self.prices = prices or _BUILTIN_BOOK
        self.roots = ROOTS if roots is None else roots
        self.max_age = max_age_days * 86400
        self.read_at = 0.0  # when the last complete scan of this run began
        with history.setup(), history.connect() as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(token_usage)")}
            if (
                columns and "source" not in columns
            ):  # schema v1 had no per-file attribution: rebuild from scratch
                db.executescript("DROP TABLE token_usage; DROP TABLE IF EXISTS ledger_files;")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS ledger_files (
                    path TEXT PRIMARY KEY, offset INTEGER, size INTEGER, last_key TEXT);
                CREATE TABLE IF NOT EXISTS token_usage (
                    provider TEXT, model TEXT, hour INTEGER, source TEXT DEFAULT '',
                    input REAL, cache_read REAL, cache_write_5m REAL, cache_write_1h REAL, output REAL,
                    PRIMARY KEY (provider, model, hour, source));
                CREATE TABLE IF NOT EXISTS codex_overage (
                    model TEXT, hour INTEGER, source TEXT DEFAULT '', mult REAL DEFAULT 1.0,
                    input REAL, cache_read REAL, cache_write_5m REAL, cache_write_1h REAL, output REAL,
                    PRIMARY KEY (model, hour, source, mult));
                CREATE TABLE IF NOT EXISTS recent_requests (
                    provider TEXT, model TEXT, source TEXT, ts REAL,
                    input REAL, cache_read REAL, cache_write REAL, output REAL);
                CREATE INDEX IF NOT EXISTS recent_requests_ts ON recent_requests (ts);
            """)
            request_columns = {row[1] for row in db.execute("PRAGMA table_info(recent_requests)")}
            if "account" not in request_columns:  # schema v3: which login made the request (Codex)
                db.execute("ALTER TABLE recent_requests ADD COLUMN account TEXT")
            file_columns = {row[1] for row in db.execute("PRAGMA table_info(ledger_files)")}
            if "last_model" not in file_columns:
                db.execute("ALTER TABLE ledger_files ADD COLUMN last_model TEXT")
            if "last_account" not in file_columns:
                db.execute("ALTER TABLE ledger_files ADD COLUMN last_account TEXT")
            if "last_tier" not in file_columns:
                db.execute("ALTER TABLE ledger_files ADD COLUMN last_tier TEXT")
            self._repair_codex_models_once(db)
            self._backfill_codex_overage_once(db)

    def _repair_codex_models_once(self, db):
        """One-time repair: earlier incremental scans forgot turn_context's model after offset > 0 and fell
        back to 'gpt'. Reset only affected files that still exist on disk so the next scan reprices them."""
        db.execute("CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT)")
        if db.execute("SELECT 1 FROM prefs WHERE key='codex_model_repair_v1'").fetchone():
            return
        if not self.roots.get("codex"):
            return
        sources = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT source FROM token_usage "
                "WHERE provider='codex' AND model='gpt' AND source != '' AND source != 'demo'"
            )
        ]
        for source in sources:
            if not Path(source).is_file():
                continue
            db.execute("DELETE FROM ledger_files WHERE path=?", (source,))
            db.execute("DELETE FROM token_usage WHERE provider='codex' AND source=?", (source,))
            db.execute("DELETE FROM recent_requests WHERE provider='codex' AND source=?", (source,))
        db.execute("INSERT OR REPLACE INTO prefs VALUES ('codex_model_repair_v1', '1')")

    def _backfill_codex_overage_once(self, db):
        """One-time backfill: populate `codex_overage` & `last_tier` strictly up to each file's indexed `offset`."""
        db.execute("CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT)")
        if db.execute("SELECT 1 FROM prefs WHERE key='codex_overage_backfill_v1'").fetchone():
            return
        rows = db.execute(
            "SELECT lf.path, lf.offset FROM ledger_files lf "
            "WHERE lf.offset > 0 AND ("
            "  lf.last_account IS NOT NULL "
            "  OR EXISTS (SELECT 1 FROM token_usage tu WHERE tu.provider='codex' AND tu.source = lf.path)"
            ")"
        ).fetchall()
        for source, lf_offset in rows:
            p = Path(source)
            try:
                st = p.stat()
            except OSError:
                continue
            if not p.is_file() or st.st_size < lf_offset:
                continue
            state: dict = {}
            overage_buckets: dict[tuple[str, int, float], Totals] = {}
            pos = 0
            try:
                with open(p, "rb") as fh:
                    while pos < lf_offset:
                        line = fh.readline()
                        if not line or not line.endswith(b"\n") or pos + len(line) > lf_offset:
                            break
                        pos += len(line)
                        event = parse_codex(line, state)
                        if event is None or not state.get("last_overage"):
                            continue
                        at, model, totals = event
                        mult = float(state.get("last_mult") or 1.0)
                        overage_buckets.setdefault((model, int(at // 3600), mult), Totals()).add(totals)
            except OSError:
                continue
            db.execute("DELETE FROM codex_overage WHERE source=?", (source,))
            for (model, hour, mult), t in overage_buckets.items():
                db.execute(
                    "INSERT INTO codex_overage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        model,
                        hour,
                        source,
                        mult,
                        t.input,
                        t.cache_read,
                        t.cache_write_5m,
                        t.cache_write_1h,
                        t.output,
                    ),
                )
            db.execute(
                "UPDATE ledger_files SET last_tier = ?, last_key = COALESCE(?, last_key) WHERE path = ?",
                (state.get("service_tier", ""), state.get("last_key"), source),
            )
        db.execute("INSERT OR REPLACE INTO prefs VALUES ('codex_overage_backfill_v1', '1')")

    # ── scanning ──
    _UNSET = object()

    def scan(self, now: float) -> int:
        """Tail every transcript changed recently; returns the number of usage events added."""
        with self.history.connect() as db:
            known = {
                path: (offset, size, last_key, last_model, last_account, last_tier)
                for path, offset, size, last_key, last_model, last_account, last_tier in db.execute(
                    "SELECT path, offset, size, last_key, last_model, last_account, last_tier FROM ledger_files"
                ).fetchall()
            }
        added, complete = 0, True
        for provider, root in self.roots.items():
            if not root.is_dir():
                continue
            for path in root.rglob(PATTERNS.get(provider, "*.jsonl")):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if now - stat.st_mtime > self.max_age:
                    continue
                row = known.get(str(path))
                for _ in range(5):  # again from where another process left off, when that one was faster
                    try:
                        if provider == "agy":
                            added += self._scan_sqlite(provider, path, stat, now, row=row)
                        else:
                            added += self._scan_file(provider, path, stat.st_size, now, row=row)
                        break
                    except _Overtaken:
                        row = self._UNSET
                else:
                    complete = False
        with self.history.connect() as db:
            db.execute("DELETE FROM recent_requests WHERE ts < ?", (now - RECENT_WINDOW,))
            self._backfill_logins(db, known=known)
        if complete:
            self.read_at = now
        return added

    def _backfill_logins(self, db, known: dict | None = None):
        """Codex requests & files stored before the login column existed: read each session's first line once."""
        req_sources = {
            row[0]
            for row in db.execute(
                "SELECT DISTINCT source FROM recent_requests WHERE provider='codex' AND account IS NULL"
            )
            if row[0] and row[0] != "demo"
        }
        null_files = (
            {p for p, r in known.items() if r[4] is None}
            if known is not None
            else {row[0] for row in db.execute("SELECT path FROM ledger_files WHERE last_account IS NULL")}
        )
        file_sources: set[str] = set()
        if null_files and "codex" in self.roots:
            file_sources = {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT source FROM token_usage WHERE provider='codex' AND source != '' AND source != 'demo'"
                )
                if row[0] in null_files
            }
        for source in req_sources | file_sources:
            state: dict = {}
            try:
                with open(source, "rb") as fh:
                    parse_codex(fh.readline(), state)
            except OSError:
                pass
            account = state.get("account") or ""
            if source in req_sources:
                db.execute(
                    "UPDATE recent_requests SET account=? WHERE source=? AND account IS NULL",
                    (account, source),
                )
            if source in file_sources:
                db.execute(
                    "UPDATE ledger_files SET last_account=? WHERE path=? AND last_account IS NULL",
                    (account, source),
                )

    @staticmethod
    def _alone(db, path: Path, row) -> None:
        """Begin to write what was read of this file. Another board, or a feed, may have added the same lines, or a
        later state, while it was read: then nothing of it counts."""
        db.execute("BEGIN IMMEDIATE")
        stored = db.execute("SELECT offset, size FROM ledger_files WHERE path=?", (str(path),)).fetchone()
        if (stored and tuple(stored)) != (row and tuple(row[:2])):
            raise _Overtaken

    def _scan_sqlite(self, provider: str, path: Path, stat, now: float = 0.0, row=_UNSET) -> int:
        """Antigravity conversation DBs are rewritten in place: re-read the whole file when size/mtime change."""
        stamp = int(stat.st_mtime)
        if row is self._UNSET:
            with self.history.connect() as db:
                row = db.execute(
                    "SELECT offset, size FROM ledger_files WHERE path=?", (str(path),)
                ).fetchone()
            try:
                stat = path.stat()  # it is read anew
            except OSError:
                return 0
            stamp = int(stat.st_mtime)
        if row and row[0] == stamp and row[1] == stat.st_size:
            return 0
        from . import agy_tokens as agy_usage

        buckets: dict[tuple[str, int], Totals] = {}
        requests: list[tuple] = []
        try:
            for record in agy_usage.iter_usage(path):
                totals = Totals(
                    input=float(record.get("input_tokens") or 0),
                    cache_read=float(record.get("cached_tokens") or 0),
                    output=float(record.get("output_tokens") or 0),  # already includes thinking tokens
                )
                model = str(record.get("model") or "gemini")
                buckets.setdefault((model, int(record["ts"] // 3600)), Totals()).add(totals)
                if now and record["ts"] >= now - RECENT_WINDOW:
                    requests.append((provider, model, str(path), float(record["ts"]), totals, None))
        except Exception:
            return 0  # locked or half-written database: try again on the next refresh
        with self.history.connect() as db:
            self._alone(db, path, row)
            db.execute("DELETE FROM token_usage WHERE provider=? AND source=?", (provider, str(path)))
            db.execute("DELETE FROM recent_requests WHERE source=?", (str(path),))
            self._store_requests(db, requests)
            for (model, hour), t in buckets.items():
                db.execute(
                    "INSERT OR REPLACE INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        provider,
                        model,
                        hour,
                        str(path),
                        t.input,
                        t.cache_read,
                        t.cache_write_5m,
                        t.cache_write_1h,
                        t.output,
                    ),
                )
            db.execute(
                "INSERT OR REPLACE INTO ledger_files (path, offset, size, last_key, last_model, last_account) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(path), stamp, stat.st_size, None, None, None),
            )
        return len(buckets)

    def _scan_file(self, provider: str, path: Path, size: int, now: float = 0.0, row=_UNSET) -> int:
        if row is self._UNSET:
            with self.history.connect() as db:
                row = db.execute(
                    "SELECT offset, size, last_key, last_model, last_account, last_tier FROM ledger_files WHERE path=?",
                    (str(path),),
                ).fetchone()
            try:
                size = path.stat().st_size  # it is read anew, and can have become shorter too
            except OSError:
                return 0
        truncated = bool(row and row[1] > size)
        if row and row[1] <= size:
            offset, last_key, last_model, last_account = row[0], row[2], row[3], row[4]
            last_tier = row[5] if len(row) > 5 else None
        else:
            offset, last_key, last_model, last_account, last_tier = 0, None, None, None, None
        if offset >= size:
            return 0
        state: dict = {"last_key": last_key}
        if last_model:
            state["model"] = last_model
        if last_account:
            state["account"] = last_account
        if last_tier is not None:
            state["service_tier"] = last_tier
        buckets: dict[tuple[str, int], Totals] = {}
        overage_buckets: dict[tuple[str, int, float], Totals] = {}
        requests: list[tuple] = []
        parse = PARSERS[provider]
        try:
            with open(path, "rb") as fh:
                if provider == "codex" and offset:
                    if not state.get("account"):
                        parse(fh.readline(), state)
                    if not state.get("model") or "service_tier" not in state:
                        fh.seek(0)
                        pos = 0
                        while pos < offset:
                            header = fh.readline()
                            if not header:
                                break
                            pos += len(header)
                            if b'"turn_context"' in header or b'"session_meta"' in header:
                                parse(header, state)
                        state.setdefault("service_tier", "")
                fh.seek(offset)
                while True:
                    line = fh.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):  # partial last line: wait for the writer to finish it
                        break
                    offset += len(line)
                    event = parse(line, state)
                    if event is None:
                        continue
                    at, model, totals = event
                    hour = int(at // 3600)
                    buckets.setdefault((model, hour), Totals()).add(totals)
                    if provider == "codex" and state.get("last_overage"):
                        mult = float(state.get("last_mult") or 1.0)
                        overage_buckets.setdefault((model, hour, mult), Totals()).add(totals)
                    if now and at >= now - RECENT_WINDOW:
                        requests.append((provider, model, str(path), at, totals, state.get("account")))
        except OSError:
            return 0
        with self.history.connect() as db:
            self._alone(db, path, row)
            if truncated:
                db.execute("DELETE FROM token_usage WHERE provider=? AND source=?", (provider, str(path)))
                db.execute("DELETE FROM codex_overage WHERE source=?", (str(path),))
                db.execute("DELETE FROM recent_requests WHERE source=?", (str(path),))
            for (model, hour), t in buckets.items():
                db.execute(
                    "INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(provider, model, hour, source) DO UPDATE SET input=input+excluded.input, "
                    "cache_read=cache_read+excluded.cache_read, cache_write_5m=cache_write_5m+excluded.cache_write_5m, "
                    "cache_write_1h=cache_write_1h+excluded.cache_write_1h, output=output+excluded.output",
                    (
                        provider,
                        model,
                        hour,
                        str(path),
                        t.input,
                        t.cache_read,
                        t.cache_write_5m,
                        t.cache_write_1h,
                        t.output,
                    ),
                )
            for (model, hour, mult), t in overage_buckets.items():
                db.execute(
                    "INSERT INTO codex_overage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(model, hour, source, mult) DO UPDATE SET input=input+excluded.input, "
                    "cache_read=cache_read+excluded.cache_read, cache_write_5m=cache_write_5m+excluded.cache_write_5m, "
                    "cache_write_1h=cache_write_1h+excluded.cache_write_1h, output=output+excluded.output",
                    (
                        model,
                        hour,
                        str(path),
                        mult,
                        t.input,
                        t.cache_read,
                        t.cache_write_5m,
                        t.cache_write_1h,
                        t.output,
                    ),
                )
            self._store_requests(db, requests)
            db.execute(
                "INSERT OR REPLACE INTO ledger_files "
                "(path, offset, size, last_key, last_model, last_account, last_tier) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(path),
                    offset,
                    max(size, offset),  # it may have grown while it was read
                    state.get("last_key"),
                    state.get("model"),
                    state.get("account") or ("" if provider == "codex" else None),
                    state.get("service_tier", "") if provider == "codex" else None,
                ),
            )
        return len(buckets)

    @staticmethod
    def _store_requests(db, requests):
        db.executemany(
            "INSERT INTO recent_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (p, m, src, at, t.input, t.cache_read, t.cache_write_5m + t.cache_write_1h, t.output, acct)
                for p, m, src, at, t, acct in requests
            ],
        )

    # ── reading ──
    def rows_since(self, hour: int) -> list[tuple]:
        """(provider, model, hour, input, cache read, cache write 5m, cache write 1h, output, rows) from that hour on."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT provider, model, hour, SUM(input), SUM(cache_read), SUM(cache_write_5m), "
                "SUM(cache_write_1h), SUM(output), COUNT(*) "
                "FROM token_usage WHERE hour >= ? GROUP BY provider, model, hour ORDER BY hour",
                (hour,),
            ).fetchall()

    def summary(self, now: float, days: int = 7, since: float | None = None, more=()) -> Summary:
        """Totals since `since` (epoch) or over the last `days`; daily buckets always cover `days`. `more` are rows
        like those of `rows_since`, from other devices."""
        since_hour, last_hour = (
            int(((now - days * 86400) if since is None else since) // 3600),
            int(now // 3600),
        )
        rows = [row for row in (*self.rows_since(since_hour), *more) if since_hour <= row[2] <= last_hour]
        summary = Summary()
        today = datetime.fromtimestamp(now).date()
        per_day: dict = {}
        per_hour: dict[int, float] = {}
        local_hours: dict[int, datetime] = {}
        for provider, model, hour, inp, read, w5, w1, out, cnt in rows:
            inp, read, w5, w1, out = inp or 0.0, read or 0.0, w5 or 0.0, w1 or 0.0, out or 0.0
            generation, cache = self.prices.split(model, inp, out, read, w5, w1)
            usd = generation + cache
            summary.cost[provider] = summary.cost.get(provider, 0.0) + usd
            summary.generation[provider] = summary.generation.get(provider, 0.0) + generation
            summary.cache[provider] = summary.cache.get(provider, 0.0) + cache
            summary.by_model[model] = summary.by_model.get(model, 0.0) + usd
            used = Totals(inp, read, w5, w1, out)
            summary.tokens.setdefault(provider, Totals()).add(used)
            summary.model_tokens.setdefault(model, Totals()).add(used)
            local = local_hours.get(hour)
            if local is None:
                local = local_hours[hour] = datetime.fromtimestamp(hour * 3600)
            summary.hourly[local.hour] += usd
            day_gen, day_cache = per_day.get(local.date(), (0.0, 0.0))
            per_day[local.date()] = (day_gen + generation, day_cache + cache)
            per_hour[hour] = per_hour.get(hour, 0.0) + usd
            summary.events += cnt
        for offset in range(days - 1, -1, -1):
            day = today - timedelta(offset)  # not by seconds: a day can have 23 or 25 hours
            label = "Today" if day == today else day.strftime("%a")
            gen, cache = per_day.get(day, (0.0, 0.0))
            summary.daily.append((label, gen + cache))
            summary.daily_split.append((label, gen, cache))
        summary.series = sorted(per_hour.items())
        return summary

    def rhythm_weights(self, now: float, days: int = 30) -> list[float]:
        """USD per hour-of-week (168 buckets, Monday 00h first) over the last `days`; the user's own rhythm."""
        since_hour = int((now - days * 86400) // 3600)
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT provider, model, hour, SUM(input), SUM(cache_read), SUM(cache_write_5m), "
                "SUM(cache_write_1h), SUM(output), COUNT(*) "
                "FROM token_usage WHERE hour >= ? GROUP BY provider, model, hour",
                (since_hour,),
            ).fetchall()
        weights = [0.0] * 168
        local_hours: dict[int, datetime] = {}
        for _provider, model, hour, inp, read, w5, w1, out, _cnt in rows:
            local = local_hours.get(hour)
            if local is None:
                local = local_hours[hour] = datetime.fromtimestamp(hour * 3600)
            weights[local.weekday() * 24 + local.hour] += self.prices.cost(
                model, inp or 0.0, out or 0.0, read or 0.0, w5 or 0.0, w1 or 0.0
            )
        return weights

    def requests_since(self, since: float):
        """Request-level rows (provider, model, ts, input, cache_read, cache_write, output) newer than `since`."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT provider, model, ts, input, cache_read, cache_write, output FROM recent_requests "
                "WHERE ts >= ? ORDER BY ts",
                (since,),
            ).fetchall()

    def models_since(self, since: float) -> tuple[list[tuple[str, str, str, float]], dict[str, float]]:
        """What `domain.running.Models` is made of, read in one go so that its parts agree: (provider, transcript,
        model, output tokens) since that hour, and when each Claude Code subagent that began since then did. That is
        exact while its first request is on record (two days), and to the hour before that."""
        subagents = "provider = 'claude' AND source LIKE '%/subagents/%'"
        hour = int(since // 3600)
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT provider, source, model, sum(output) FROM token_usage WHERE hour >= ? GROUP BY 1, 2, 3",
                (hour,),
            ).fetchall()
            hours = db.execute(
                f"SELECT source, min(hour) FROM token_usage WHERE {subagents} GROUP BY source HAVING max(hour) >= ?",
                (hour,),
            ).fetchall()
            first = dict(
                db.execute(
                    f"SELECT source, min(ts) FROM recent_requests WHERE {subagents} GROUP BY source"
                ).fetchall()
            )
        starts = {}
        for source, began in hours:
            at = first.get(source, 0.0)
            starts[source] = at if at // 3600 == began else began * 3600.0
        return rows, {source: at for source, at in starts.items() if at >= since}

    def at_work(self, first: float, last: float) -> list[tuple[str, str]]:
        """(provider, transcript) of the sessions that used tokens between the two times, to the hour."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT DISTINCT provider, source FROM token_usage WHERE hour BETWEEN ? AND ?",
                (int(first // 3600), int(last // 3600)),
            ).fetchall()

    def spend_since(self, since: float) -> list[tuple[str, str, float]]:
        """(provider, transcript, USD at API prices) of the requests newer than `since`.

        Request rows keep one cache-write count. How much of it was the dearer 1-hour kind comes from the hourly
        row of the same transcript, hour by hour: exact unless one hour mixes both kinds."""
        spent: dict[tuple[str, str], float] = {}
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT provider, source, model, CAST(ts / 3600 AS INTEGER), sum(input), sum(output), "
                "sum(cache_read), sum(cache_write) FROM recent_requests WHERE ts >= ? GROUP BY 1, 2, 3, 4",
                (since,),
            ).fetchall()
            for provider, source, model, hour, *tokens in rows:
                tokens_in, out, read, write = (t or 0 for t in tokens)
                share = 0.0
                if write:
                    w5, w1 = db.execute(
                        "SELECT sum(cache_write_5m), sum(cache_write_1h) FROM token_usage "
                        "WHERE provider=? AND model=? AND hour=? AND source=?",
                        (provider, model, hour, source),
                    ).fetchone()
                    share = (w1 or 0) / ((w5 or 0) + (w1 or 0) or 1)
                usd = self.prices.cost(model, tokens_in, out, read, write * (1 - share), write * share)
                spent[provider, source] = spent.get((provider, source), 0.0) + usd
        return [(p, s, usd) for (p, s), usd in spent.items()]

    def requests_by_account(self, provider: str, since: float):
        """(account_id or None, request count, last ts) per login that made requests for `provider` since `since`."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT account, count(*), max(ts) FROM recent_requests WHERE provider=? AND ts >= ? "
                "GROUP BY account ORDER BY count(*) DESC",
                (provider, since),
            ).fetchall()

    def has_1h_cache(self, provider: str, since: float) -> bool:
        """True when recent token_usage rows record 1-hour prompt-cache writes for `provider`."""
        since_hour = int(since // 3600)
        with self.history.connect() as db:
            row = db.execute(
                "SELECT 1 FROM token_usage WHERE provider=? AND hour >= ? AND cache_write_1h > 0 LIMIT 1",
                (provider, since_hour),
            ).fetchone()
        return row is not None

    def codex_overage_usd(self, account_id: str, since: float) -> float:
        """API-equivalent USD (with Fast-mode multiplier) of overage turns for `account_id` since `since`."""
        if not account_id:
            return 0.0
        since_hour = int(since // 3600)
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT co.model, co.mult, SUM(co.input), SUM(co.cache_read), "
                "SUM(co.cache_write_5m), SUM(co.cache_write_1h), SUM(co.output) "
                "FROM codex_overage co "
                "JOIN ledger_files lf ON lf.path = co.source "
                "WHERE lf.last_account = ? AND co.hour >= ? AND co.source NOT IN ('', 'demo') "
                "GROUP BY co.model, co.mult",
                (account_id, since_hour),
            ).fetchall()
        total = 0.0
        for model, mult, inp, read, w5, w1, out in rows:
            usd = self.prices.cost(model, inp or 0.0, out or 0.0, read or 0.0, w5 or 0.0, w1 or 0.0)
            total += usd * float(mult or 1.0)
        return total

    def codex_credit_stats(
        self,
        now: float,
        month_since: float,
        days: int = 30,
        account_cycles: dict[str, float] | None = None,
    ) -> CodexCreditStats:
        """Per-account cycle Codex spend, overage credit spend, and 30-day median session cost per model."""
        default_hour = int(month_since // 3600)
        cycle_hours = {acct: int(ts // 3600) for acct, ts in (account_cycles or {}).items() if acct}
        min_cycle_hour = min([default_hour, *cycle_hours.values()])
        lookback_hour = min(min_cycle_hour, int((now - days * 86400) // 3600))
        since_30d_hour = int((now - days * 86400) // 3600)
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT lf.last_account, tu.model, tu.source, tu.hour, "
                "tu.input, tu.cache_read, tu.cache_write_5m, tu.cache_write_1h, tu.output "
                "FROM token_usage tu "
                "LEFT JOIN ledger_files lf ON lf.path = tu.source "
                "WHERE tu.provider = 'codex' AND tu.hour >= ? AND tu.source NOT IN ('', 'demo')",
                (lookback_hour,),
            ).fetchall()
            ov_rows = db.execute(
                "SELECT lf.last_account, co.model, co.source, co.hour, co.mult, "
                "co.input, co.cache_read, co.cache_write_5m, co.cache_write_1h, co.output "
                "FROM codex_overage co "
                "LEFT JOIN ledger_files lf ON lf.path = co.source "
                "WHERE co.hour >= ? AND co.source NOT IN ('', 'demo')",
                (min_cycle_hour,),
            ).fetchall()
        acct_sources: dict[str, set[str]] = {}
        acct_usd: dict[str, float] = {}
        session_usd: dict[tuple[str, str], float] = {}
        for acct, model, source, hour, inp, read, w5, w1, out in rows:
            usd = self.prices.cost(model, inp or 0.0, out or 0.0, read or 0.0, w5 or 0.0, w1 or 0.0)
            if usd > 0 and hour >= since_30d_hour:
                session_usd[(model, source)] = session_usd.get((model, source), 0.0) + usd
            if acct:
                key = str(acct)
                target_hour = cycle_hours.get(key, default_hour)
                if hour >= target_hour:
                    acct_sources.setdefault(key, set()).add(source)
                    acct_usd[key] = acct_usd.get(key, 0.0) + usd
        ov_sources: dict[str, set[str]] = {}
        ov_usd: dict[str, float] = {}
        for acct, model, source, hour, mult, inp, read, w5, w1, out in ov_rows:
            if not acct:
                continue
            key = str(acct)
            target_hour = cycle_hours.get(key, default_hour)
            if hour < target_hour:
                continue
            usd = self.prices.cost(model, inp or 0.0, out or 0.0, read or 0.0, w5 or 0.0, w1 or 0.0) * float(
                mult or 1.0
            )
            if usd > 0:
                ov_sources.setdefault(key, set()).add(source)
                ov_usd[key] = ov_usd.get(key, 0.0) + usd
        by_model: dict[str, list[float]] = {}
        for (model, _source), usd in session_usd.items():
            by_model.setdefault(model, []).append(usd)
        medians = [
            (model, statistics.median(vals), len(vals))
            for model, vals in sorted(by_model.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:3]
            if vals
        ]
        account_mtd = {acct: (len(srcs), acct_usd.get(acct, 0.0)) for acct, srcs in acct_sources.items()}
        account_overage = {acct: (len(srcs), ov_usd.get(acct, 0.0)) for acct, srcs in ov_sources.items()}
        return CodexCreditStats(
            account_mtd=account_mtd,
            model_medians=tuple(medians),
            account_overage=account_overage,
        )

    def seed_requests(self, rows):
        """Insert synthetic (provider, model, ts, input, cache_read, cache_write, output[, account]) requests (demo)."""
        with self.history.connect() as db:
            db.executemany(
                "INSERT INTO recent_requests VALUES (?, ?, 'demo', ?, ?, ?, ?, ?, ?)",
                [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7] if len(r) > 7 else None) for r in rows],
            )

    def seed(self, rows):
        """Insert synthetic (provider, model, hour, input, cache_read, w5m, w1h, output) rows (demo)."""
        with self.history.connect() as db:
            db.executemany("INSERT OR REPLACE INTO token_usage VALUES (?, ?, ?, 'demo', ?, ?, ?, ?, ?)", rows)


def utc_hour(stamp: str) -> int:
    """Helper for tests: ISO timestamp → epoch hour bucket."""
    return int(
        datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp() // 3600
    )


__all__ = [
    "CodexCreditStats",
    "Ledger",
    "Summary",
    "Totals",
    "PRICES",
    "cost_usd",
    "price_for",
    "utc_hour",
    "ROOTS",
    "os",
]
