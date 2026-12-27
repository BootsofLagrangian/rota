"""A name for this machine that says nothing about it, and the order of its histories."""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

from filelock import FileLock

ID = re.compile(r"[0-9a-f]{16}")


def new_id() -> str:
    return secrets.token_hex(8)


def _read(file: Path) -> tuple[str, str, int]:
    """(id, history in use, its number); an empty id when there is no such file, or none that can be read."""
    try:
        name, history, number = file.read_text(encoding="utf-8", errors="replace").split()
        if ID.fullmatch(name) and ID.fullmatch(history):
            return name, history, int(number)
    except (OSError, ValueError):
        pass
    return "", "", 0


def machine(history: str = "") -> tuple[str, int]:
    """(id of this machine, number of the history in use). The id is random, and the same for every rota of this user
    here, whichever data directory it uses: two of them read the same transcripts. The number grows whenever
    another history comes into use, be it a new one or one that was put back. The file stands beside the state
    directory, which may still have to be moved to its name."""
    file = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "rota-machine"
    name, known, number = _read(file)
    if not name or (history and history != known):
        file.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(f"{file}.lock", timeout=60):
            name, known, number = _read(file)
            if not name or (history and history != known):
                name = name or new_id()  # one that cannot be read is replaced: devices have to be added again
                known, number = history or known or new_id(), number + 1
                draft = file.with_name(f"{file.name}.new")
                draft.write_text(f"{name}\n{known}\n{number}\n", encoding="utf-8")
                os.replace(draft, file)
    return name, number
