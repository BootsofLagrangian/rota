"""The notes inbox: what looks wrong is written down here, and whoever takes the note repairs it.

A note is a GitHub issue in a *private* repository the user names once (``rota notes setup OWNER/REPO``), so
every host sees the same list. Finding and fixing are separate on purpose: whoever writes a note need not be
sure, and nothing is repaired just because it looked odd.

Everything rota writes on an issue ends with a marker line, and a note's state is read back from its comments:

- open      nobody has it, or the last repair attempt failed
- taken     a live claim (the earliest unexpired claim wins, so two hosts never work on one note)
- question  a repair stopped to ask; a comment without a marker answers it and opens the note again
- pr        a pull request waits for review

Only an open note can be claimed, and only the winning claim can end in a result, so a late comment from another
host changes nothing.

A note closed as "not planned" was judged not to be a problem. Its key is never filed again.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .doctor import sanitize

PREF = "notes_repo"
LABEL = "rota-note"
KINDS = ("suspect", "feature")
CLAIM_TTL_S = 2 * 3600  # longer than the agent's own time limit plus the checks after it
MAX_FAILURES = 2  # after that a person looks first
_QUERY = """query($owner: String!, $name: String!, $label: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 50, after: $cursor, labels: [$label]) {
      pageInfo { hasNextPage endCursor }
      nodes { number title body url state stateReason comments(last: 100) { nodes { body createdAt } } }
    }
  }
}"""

_KEY = re.compile(r"<!-- rota-key:([a-z0-9-]+) -->")
_MARK = re.compile(r"<!-- rota:(claim|failed|question|pr|rejected) ?(\S*) ?(\S*) -->")


class InboxError(RuntimeError):
    pass


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", "GitHub CLI (gh) is not installed")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "gh did not answer within 60 s")


def key_of(text: str) -> str:
    """The id of a symptom: a digest, so it says nothing about the accounts. A digest is its own id; keys from
    before digests were used are hashed when read, and still match."""
    if re.fullmatch(r"[0-9a-f]{16}", text):
        return text
    same = " ".join(text.lower().split())  # punctuation stays: a report can be about one glyph
    return hashlib.sha256(same.encode()).hexdigest()[:16]


def scrub(text: str, identities=()) -> str:
    """Mask this machine's accounts and anything shaped like a secret."""
    for x in sorted(identities, key=len, reverse=True):
        text = text.replace(x, "<account>")
    return sanitize(text)


@dataclass(frozen=True)
class Note:
    title: str
    body: str = ""
    kind: str = "suspect"
    key: str = ""  # stable id of the symptom; the same key is filed once
    quote: str = ""  # an agent's proof, copied character by character from what it was looking at


@dataclass(frozen=True)
class Item:
    number: int
    title: str
    body: str
    url: str
    key: str
    state: str  # "open" | "taken" | "question" | "pr" | "fixed" | "not a problem"
    comments: tuple[str, ...] = ()
    pr: str = ""
    claim: str = ""  # the winning claim while the note is taken

    @property
    def closed(self) -> bool:
        return self.state in {"fixed", "not a problem"}


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _state(comments: list[dict], now: float) -> tuple[str, str, str]:
    """(state, pull request, winning claim) from the comments, oldest first."""
    state, pr, claim, claimed_at, failures = "open", "", "", 0.0, 0
    for c in comments:
        marks = _MARK.findall(c.get("body") or "")
        if not marks:
            if state == "question":
                state, failures = "open", 0
            continue
        kind, nonce, url = marks[-1]
        at = _epoch(c["createdAt"])
        if kind == "claim":
            if state == "open" or (state == "taken" and at - claimed_at >= CLAIM_TTL_S):
                state, claim, claimed_at = "taken", nonce, at
        elif kind == "rejected":
            if state == "pr":
                state = "question"
        elif state != "taken" or nonce != claim:
            continue  # not from the host that has the note
        elif kind == "failed":
            failures += 1
            state = "question" if failures >= MAX_FAILURES else "open"
        elif kind == "question":
            state = "question"
        else:
            state, pr = "pr", url
    if state == "taken" and now - claimed_at >= CLAIM_TTL_S:
        state = "open"
    return state, pr if state == "pr" else "", claim if state == "taken" else ""


class Inbox:
    def __init__(self, repo: str, runner: Callable = _run, identities: Callable = tuple, clock=time.time):
        self.repo, self.runner, self.identities, self.clock = repo, runner, identities, clock
        self._masked: tuple | None = None

    def _gh(self, *args: str) -> str:
        done = self.runner(["gh", *args])
        if done.returncode != 0:
            raise InboxError(sanitize((done.stderr or "").strip())[:200] or "gh failed")
        return done.stdout

    def _scrub(self, text: str) -> str:
        if self._masked is None:
            self._masked = tuple(self.identities())
        return scrub(text, self._masked)

    def _require_private(self) -> None:
        """Notes describe the user's accounts. Asked before every write: a repair takes long enough for that to change."""
        info = json.loads(self._gh("repo", "view", self.repo, "--json", "visibility,hasIssuesEnabled"))
        if info.get("visibility") != "PRIVATE":
            raise InboxError(f"{self.repo} is not private; notes can describe your accounts")
        if not info.get("hasIssuesEnabled"):
            raise InboxError(f"issues are turned off in {self.repo}")

    def setup(self) -> None:
        self._require_private()
        self._gh("label", "create", LABEL, "-R", self.repo, "--force", "--description", "Filed by rota")

    def _raw(self) -> list[dict]:
        """Every note. GraphQL, because `gh issue list` cannot say why an issue was closed (gh 2.x, 2026-12)."""
        owner, _, name = self.repo.partition("/")
        out, cursor = [], ""
        while True:
            page = ["-f", f"cursor={cursor}"] if cursor else []
            reply = self._gh(
                "api", "graphql", "-f", f"query={_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                "-f", f"label={LABEL}", *page,
            )  # fmt: skip
            issues = json.loads(reply)["data"]["repository"]["issues"]
            out += [{**n, "comments": n["comments"]["nodes"]} for n in issues["nodes"]]
            if not issues["pageInfo"]["hasNextPage"]:
                return out
            cursor = issues["pageInfo"]["endCursor"]

    def items(self) -> list[Item]:
        out = []
        for raw in self._raw():
            comments = raw.get("comments") or []
            state, pr, claim = _state(comments, self.clock())
            if raw["state"] == "CLOSED":
                state = "not a problem" if raw.get("stateReason") == "NOT_PLANNED" else "fixed"
                claim = ""
            key = _KEY.search(raw.get("body") or "")
            said = tuple(self._scrub(c.get("body") or "") for c in comments)  # people write here too
            out.append(
                Item(
                    raw["number"], self._scrub(raw["title"]), self._scrub(raw.get("body") or ""), raw["url"],
                    key_of(key.group(1)) if key else "", state, said, pr, claim,
                )
            )  # fmt: skip
        return out

    def get(self, number: int) -> Item:
        found = next((i for i in self.items() if i.number == number), None)
        if found is None:
            raise InboxError(f"no note #{number}")
        return found

    def file(self, notes: list[Note]) -> list[str]:
        """File the notes nobody has filed yet; returns the new issues' URLs."""
        if not notes:
            return []
        known = {i.key for i in self.items() if i.state != "fixed"}
        urls = []
        for note in notes:
            kind = note.kind if note.kind in KINDS else "suspect"
            key = key_of(note.key or note.title)
            if key in known:
                continue
            known.add(key)
            title = " ".join(self._scrub(note.title).split())[:120]
            body = f"{self._scrub(note.body).strip()}\n\n<!-- rota-key:{key} -->"
            self._require_private()
            out = self._gh(
                "issue", "create", "-R", self.repo, "--label", LABEL,
                "--title", f"[{kind}] {title}", "--body", body,
            )  # fmt: skip
            urls.append(out.strip().splitlines()[-1])
        return urls

    def _comment(self, number: int, text: str) -> None:
        self._require_private()
        self._gh("issue", "comment", str(number), "-R", self.repo, "--body", text)

    def _mark(self, number: int, text: str, mark: str) -> None:
        self._comment(number, f"{self._scrub(text)}\n\n<!-- rota:{mark} -->")

    def claim(self, number: int) -> str:
        """Take the note; returns the claim, or "". Read back: when two hosts claim at once, the first wins."""
        if self.get(number).state != "open":
            return ""
        nonce = secrets.token_hex(8)
        self._mark(number, "Taken by a coding agent.", f"claim {nonce}")
        return nonce if self.get(number).claim == nonce else ""

    def failed(self, number: int, claim: str, why: str) -> None:
        self._mark(number, f"The repair did not work out: {why}", f"failed {claim}")

    def question(self, number: int, claim: str, text: str) -> None:
        self._mark(number, text, f"question {claim}")

    def pull_request(self, number: int, claim: str, url: str, proof: str = "") -> None:
        text = f"Pull request waiting for review: {url}" + (f"\n\n{proof}" if proof else "")
        self._mark(number, text, f"pr {claim} {url}")

    def answer(self, number: int, text: str) -> None:
        self.get(number)
        self._comment(number, self._scrub(text))

    def close(self, number: int, why: str = "", fixed: bool = False) -> None:
        self.get(number)
        if why:
            self._comment(number, self._scrub(why))
        reason = "completed" if fixed else "not planned"
        self._gh("issue", "close", str(number), "-R", self.repo, "--reason", reason)

    def settle(self) -> None:
        """Follow up on pull requests: merged closes the note, rejected turns it into a question."""
        for item in self.items():
            if item.state != "pr":
                continue
            state = self._gh("pr", "view", item.pr, "--json", "state", "-q", ".state").strip()
            if state == "MERGED":
                self.close(item.number, fixed=True)
            elif state == "CLOSED":
                text = "The pull request was closed without merging. What should change?"
                self._mark(item.number, text, "rejected")


def parse_notes(text: str, limit: int = 3) -> list[Note]:
    """Notes from an agent's reply: the JSON list in it, tolerating prose or a code fence around it."""
    start, end = text.find("["), text.rfind("]")
    try:
        rows = json.loads(text[start : end + 1]) if 0 <= start < end else []
    except ValueError:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not str(r.get("title") or "").strip():
            continue
        quote = str(r.get("quote") or "").strip("\n")
        body = f"**Seen:** {r.get('seen') or '-'}\n\n**Not known:** {r.get('unknown') or '-'}"
        body += f"\n\n**Copied from the source:**\n```\n{quote.replace('```', '')}\n```" if quote else ""
        kind, key = str(r.get("kind") or "suspect"), str(r.get("key") or "")
        out.append(Note(str(r["title"]), body, kind, key, quote))
    return out[:limit]


def quote_of(text: str) -> str:
    """A quotation as it is compared: outer blank lines and spaces at line ends do not count, all else does."""
    return "\n".join(line.rstrip() for line in text.strip("\r\n").splitlines())


def grounded(quote: str, sources: list[str]) -> bool:
    """The quotation is one unbroken piece of one source, character by character. A claim nobody can point at is
    not a note."""
    quote = quote_of(quote)
    return len("".join(quote.split())) >= 4 and any(quote in quote_of(s) for s in sources)


NOTE_FORMAT = """[{"kind": "suspect" or "feature", "key": "short-stable-id-of-the-symptom",
  "title": "one line: where, and what looks odd", "seen": "the facts", "unknown": "what you could not tell",
  "quote": "one unbroken piece that proves it, copied exactly"}]"""
