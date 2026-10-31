"""Token ledger: what this week's work would have cost at API rates.

Claude Code (~/.claude/projects/**/*.jsonl) and Codex (~/.codex/sessions/**/*.jsonl) keep per-message token usage
in their local transcripts. The ledger tails those files incrementally (byte offsets are remembered per file), sums
tokens per provider/model/hour into SQLite, and prices them with the public per-token API rates. Nothing leaves the
machine and no transcript text is stored — only token counts.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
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


def parse_codex(line: bytes, state: dict):
    """(epoch, model, Totals) for one Codex rollout line, or None. Model comes from the preceding turn_context;
    the session's login (creator_account_id) from its session_meta line is kept in state["account"]."""
    if b'"session_meta"' in line and b'"creator_account_id"' in line:
        try:
            payload = json.loads(line).get("payload") or {}
        except ValueError:
            return None
        if payload.get("creator_account_id"):
            state["account"] = str(payload["creator_account_id"])
        return None
    if b'"turn_context"' in line:
        try:
            payload = json.loads(line).get("payload") or {}
        except ValueError:
            return None
        if payload.get("model"):
            state["model"] = str(payload["model"])
        return None
    if b'"token_count"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    payload = d.get("payload") if isinstance(d, dict) else None
    info = payload.get("info") if isinstance(payload, dict) and payload.get("type") == "token_count" else None
    usage = info.get("last_token_usage") if isinstance(info, dict) else None
    if not isinstance(usage, dict):
        return None
    at = _epoch(d.get("timestamp"))
    model = state.get("model") or "gpt"
    if at is None:
        return None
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
    daily: list[tuple[str, float]] = field(default_factory=list)  # (label, USD) oldest → newest
    daily_split: list[tuple[str, float, float]] = field(default_factory=list)  # (label, generation, cache)
    hourly: list[float] = field(default_factory=lambda: [0.0] * 24)  # USD per local hour
    series: list[tuple[int, float]] = field(default_factory=list)  # (epoch hour, USD) ascending
    events: int = 0

    @property
    def total(self) -> float:
        return sum(self.cost.values())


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
        with history.connect() as db:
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
                CREATE TABLE IF NOT EXISTS recent_requests (
                    provider TEXT, model TEXT, source TEXT, ts REAL,
                    input REAL, cache_read REAL, cache_write REAL, output REAL);
                CREATE INDEX IF NOT EXISTS recent_requests_ts ON recent_requests (ts);
            """)
            request_columns = {row[1] for row in db.execute("PRAGMA table_info(recent_requests)")}
            if "account" not in request_columns:  # schema v3: which login made the request (Codex)
                db.execute("ALTER TABLE recent_requests ADD COLUMN account TEXT")

    # ── scanning ──
    def scan(self, now: float) -> int:
        """Tail every transcript changed recently; returns the number of usage events added."""
        added = 0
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
                if provider == "agy":
                    added += self._scan_sqlite(provider, path, stat, now)
                else:
                    added += self._scan_file(provider, path, stat.st_size, now)
        with self.history.connect() as db:
            db.execute("DELETE FROM recent_requests WHERE ts < ?", (now - RECENT_WINDOW,))
            self._backfill_logins(db)
        return added

    def _backfill_logins(self, db):
        """Codex requests stored before the login column existed: read each session's first line once."""
        sources = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT source FROM recent_requests WHERE provider='codex' AND account IS NULL"
            )
        ]
        for source in sources:
            state: dict = {}
            try:
                with open(source, "rb") as fh:
                    parse_codex(fh.readline(), state)
            except OSError:
                continue
            account = state.get("account")
            if account:
                db.execute(
                    "UPDATE recent_requests SET account=? WHERE source=? AND account IS NULL",
                    (account, source),
                )
            else:  # no login recorded: mark so the file is not re-read every refresh
                db.execute(
                    "UPDATE recent_requests SET account='' WHERE source=? AND account IS NULL", (source,)
                )

    def _scan_sqlite(self, provider: str, path: Path, stat, now: float = 0.0) -> int:
        """Antigravity conversation DBs are rewritten in place: re-read the whole file when size/mtime change."""
        from . import agy_usage

        stamp = int(stat.st_mtime)
        with self.history.connect() as db:
            row = db.execute("SELECT offset, size FROM ledger_files WHERE path=?", (str(path),)).fetchone()
        if row and row[0] == stamp and row[1] == stat.st_size:
            return 0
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
                "INSERT OR REPLACE INTO ledger_files VALUES (?, ?, ?, ?)",
                (str(path), stamp, stat.st_size, None),
            )
        return len(buckets)

    def _scan_file(self, provider: str, path: Path, size: int, now: float = 0.0) -> int:
        with self.history.connect() as db:
            row = db.execute(
                "SELECT offset, size, last_key FROM ledger_files WHERE path=?", (str(path),)
            ).fetchone()
        offset, last_key = (row[0], row[2]) if row and row[1] <= size else (0, None)
        if offset >= size:
            return 0
        state = {"last_key": last_key}
        buckets: dict[tuple[str, int], Totals] = {}
        requests: list[tuple] = []
        parse = PARSERS[provider]
        try:
            with open(path, "rb") as fh:
                if provider == "codex" and offset:  # resuming mid-file: the login sits on the first line
                    parse(fh.readline(), state)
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
                    buckets.setdefault((model, int(at // 3600)), Totals()).add(totals)
                    if now and at >= now - RECENT_WINDOW:
                        requests.append((provider, model, str(path), at, totals, state.get("account")))
        except OSError:
            return 0
        with self.history.connect() as db:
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
            self._store_requests(db, requests)
            db.execute(
                "INSERT OR REPLACE INTO ledger_files VALUES (?, ?, ?, ?)",
                (str(path), offset, size, state.get("last_key")),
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
    def summary(self, now: float, days: int = 7, since: float | None = None) -> Summary:
        """Totals since `since` (epoch) or over the last `days`; daily buckets always cover `days`."""
        since_hour = int(((now - days * 86400) if since is None else since) // 3600)
        with self.history.connect() as db:
            rows = db.execute(
                "SELECT provider, model, hour, input, cache_read, cache_write_5m, cache_write_1h, output "
                "FROM token_usage WHERE hour >= ?",
                (since_hour,),
            ).fetchall()
        summary = Summary()
        today = datetime.fromtimestamp(now).date()
        per_day: dict = {}
        per_hour: dict[int, float] = {}
        for provider, model, hour, inp, read, w5, w1, out in rows:
            generation, cache = self.prices.split(model, inp, out, read, w5, w1)
            usd = generation + cache
            summary.cost[provider] = summary.cost.get(provider, 0.0) + usd
            summary.generation[provider] = summary.generation.get(provider, 0.0) + generation
            summary.cache[provider] = summary.cache.get(provider, 0.0) + cache
            summary.by_model[model] = summary.by_model.get(model, 0.0) + usd
            summary.tokens.setdefault(provider, Totals()).add(Totals(inp, read, w5, w1, out))
            local = datetime.fromtimestamp(hour * 3600)
            summary.hourly[local.hour] += usd
            day_gen, day_cache = per_day.get(local.date(), (0.0, 0.0))
            per_day[local.date()] = (day_gen + generation, day_cache + cache)
            per_hour[hour] = per_hour.get(hour, 0.0) + usd
            summary.events += 1
        for offset in range(days - 1, -1, -1):
            day = datetime.fromtimestamp(now - offset * 86400).date()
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
                "SELECT model, hour, input, cache_read, cache_write_5m, cache_write_1h, output FROM token_usage "
                "WHERE hour >= ?",
                (since_hour,),
            ).fetchall()
        weights = [0.0] * 168
        for model, hour, inp, read, w5, w1, out in rows:
            local = datetime.fromtimestamp(hour * 3600)
            weights[local.weekday() * 24 + local.hour] += self.prices.cost(model, inp, out, read, w5, w1)
        return weights

    def requests_since(self, since: float):
        """Request-level rows (provider, model, ts, input, cache_read, cache_write, output) newer than `since`."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT provider, model, ts, input, cache_read, cache_write, output FROM recent_requests "
                "WHERE ts >= ? ORDER BY ts",
                (since,),
            ).fetchall()

    def requests_by_account(self, provider: str, since: float):
        """(account_id or None, request count, last ts) per login that made requests for `provider` since `since`."""
        with self.history.connect() as db:
            return db.execute(
                "SELECT account, count(*), max(ts) FROM recent_requests WHERE provider=? AND ts >= ? "
                "GROUP BY account ORDER BY count(*) DESC",
                (provider, since),
            ).fetchall()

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


__all__ = ["Ledger", "Summary", "Totals", "PRICES", "cost_usd", "price_for", "utc_hour", "ROOTS", "os"]
