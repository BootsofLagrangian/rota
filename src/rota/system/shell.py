"""Whether a shell command starts another agent: `codex exec …` or `claude -p …` where the shell would run it.

Only commands count, not the same words in a search pattern, a comment, a here-document or an argument. This is no
shell: what hides behind a variable, an alias or a script is not found.
"""

from __future__ import annotations

import os
import re

MANY = 1_000_000  # inside a loop: one command, any number of sessions
OPENERS = {"if", "then", "else", "elif", "do", "!", "{", "time"}  # what a loop can stand behind
LOOPS, REPEATERS = {"for", "while", "until"}, {"xargs", "parallel"}
PREFIXES = {  # word in front of a command → its options that take a value
    **dict.fromkeys(("if", "then", "else", "elif", "do", "while", "until", "!", "{", "time", "exec"), ()),
    **dict.fromkeys(("command", "nohup", "setsid", "sudo", "parallel"), ()),
    "env": ("-u", "--unset", "-C", "--chdir"),
    "timeout": ("-k", "--kill-after", "-s", "--signal"),
    "nice": ("-n",),
    "stdbuf": ("-i", "-o", "-e"),
    "xargs": ("-I", "-n", "-P", "-L", "-d", "-a", "-s"),
}
SHELLS = {"bash", "sh", "zsh", "dash"}
TMUX_RUNS = {  # the tmux operations that run what they are given; what `send-keys` types may be for any program
    *("new", "new-session", "neww", "new-window", "splitw", "split-window"),
    *("respawnp", "respawn-pane", "respawnw", "respawn-window"),
}
CODEX_VALUES = {  # options of codex that take a value, before the subcommand
    *("-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval"),
    *("-C", "--cd", "-i", "--image", "--add-dir", "--enable", "--disable", "--local-provider"),
}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
DURATION = re.compile(r"\d[\d.]*[smhd]?")


def commands(text: str) -> list[list[str]]:
    """The simple commands in a shell text, each as its words, with quotes removed."""
    out: list[list[str]] = []
    outer: list[tuple[list[str], str | None, bool, str]] = []  # what a substitution interrupted
    words: list[str] = []
    word: str | None = None
    quoted = False  # inside double quotes
    here: list[str] = []  # here-documents that begin on the next line
    i, n = 0, len(text)

    def end_word():
        nonlocal word
        if word is not None:
            words.append(word)
            word = None

    def end_command():
        nonlocal words
        end_word()
        if words:
            out.append(words)
        words = []

    while i < n:
        c = text[i]
        if c == "\\":
            if text[i + 1 : i + 2] != "\n":
                word = (word or "") + text[i + 1 : i + 2]
            i += 2
            continue
        if (
            c == "`"
            and outer
            and outer[-1][3] == "`"
            or c == ")"
            and not quoted
            and outer
            and outer[-1][3] == ")"
        ):
            end_command()
            words, word, quoted, _ = outer.pop()
        elif c == "`" or text.startswith("$(", i) or c == "(" and not quoted:
            outer.append((words, word if c == "(" else word or "", quoted, "`" if c == "`" else ")"))
            words, word, quoted = [], None, False
            i += c == "$"
        elif c == '"':
            quoted, word = not quoted, word or ""
        elif quoted:
            word = (word or "") + c
        elif c == "'":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            word = (word or "") + text[i + 1 : end]
            i = end
        elif c == "#" and word is None:
            end = text.find("\n", i)
            i = (n if end < 0 else end) - 1
        elif text.startswith("<<", i):
            end_word()
            if m := re.compile(r"<<-?\s*(['\"]?)([\w.-]+)\1").match(text, i):
                here.append(m[2])
                i = m.end() - 1
            else:  # a here-string, `<<<`
                i += 2
        elif c == "\n":
            end_command()
            for mark in here:
                m = re.compile(rf"^\s*{re.escape(mark)}\s*$", re.M).search(text, i + 1)
                i = m.end() - 1 if m else n
            here = []
        elif c in ";|&)":
            end_command()
        elif c.isspace() or c in "<>":
            end_word()
        else:
            word = (word or "") + c
        i += 1
    while True:
        end_command()
        if not outer:
            return out
        words, word, quoted, _ = outer.pop()


def _after(words: list[str], with_value: tuple[str, ...]) -> list[str]:
    """The words behind the options, numbers and durations that a prefix takes."""
    while words and (words[0].startswith("-") or DURATION.fullmatch(words[0])):
        words = words[2 if words[0] in with_value else 1 :]
    return words


def _launch(words: list[str], agent: str, depth: int) -> int:
    while words:
        name = os.path.basename(words[0])
        if ASSIGNMENT.match(words[0]):
            words = words[1:]
        elif name in REPEATERS:
            return MANY if _launch(_after(words[1:], PREFIXES[name]), agent, depth) else 0
        elif name in PREFIXES:
            words = _after(words[1:], PREFIXES[name])
        else:
            break
    if not words:
        return 0
    name, args = os.path.basename(words[0]), words[1:]
    if name in SHELLS:
        for i, arg in enumerate(args):
            if not arg.startswith("-"):
                return 0
            if "c" in arg and not arg.startswith("--"):
                return launches(" ".join(args[i + 1 : i + 2]), agent, depth + 1)
        return 0
    if name == "eval":
        return launches(" ".join(args), agent, depth + 1)
    if name == "tmux":
        if not TMUX_RUNS.intersection(args):
            return 0
        inside = sum(launches(arg, agent, depth + 1) for arg in args if " " in arg)
        at = next((i for i, arg in enumerate(args) if os.path.basename(arg) == agent), None)
        return inside + (_launch(args[at:], agent, depth) if at is not None else 0)
    if name != agent or "--help" in args or "-h" in args:
        return 0
    if agent == "claude":
        return int("-p" in args or "--print" in args)
    while args and args[0].startswith("-"):
        args = args[2 if args[0] in CODEX_VALUES else 1 :]
    return int(args[:1] in (["exec"], ["e"], ["review"]))


def launches(command: str, agent: str, depth: int = 0) -> int:
    """How many sessions of `agent` ("codex" or "claude") the command starts; MANY when it does so in a loop."""
    if agent not in command or depth > 3:
        return 0
    count = loops = 0
    for words in commands(command):
        loops += next((w for w in words if w not in OPENERS), "") in LOOPS
        if started := _launch(words, agent, depth):
            count += MANY if loops else started
        loops -= words[0] == "done" and loops > 0
    return min(count, MANY)
