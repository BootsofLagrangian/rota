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


def _read(file: Path) -> list[str]:
    try:
        lines = file.read_text(encoding="utf-8", errors="replace").split()
    except OSError:
        return []
    return lines if lines and all(ID.fullmatch(line) for line in lines) else []


def machine(history: str = "") -> tuple[str, int]:
    """(id of this machine, number of this history among those it had). The id is random, and the same for every rota
    of this user here, whichever data directory it uses: two of them read the same transcripts. A history that was
    thrown away has a lower number than the one that follows it. The file stands beside the state directory, which
    may still have to be moved to its name."""
    file = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "rota-machine"
    known = _read(file)
    if not known or (history and history not in known[1:]):
        file.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(f"{file}.lock", timeout=60):
            known = _read(file) or [
                new_id()
            ]  # one that cannot be read is replaced: devices have to be added again
            if history and history not in known[1:]:
                known.append(history)
            draft = file.with_name(f"{file.name}.new")
            draft.write_text("\n".join(known) + "\n", encoding="utf-8")
            os.replace(draft, file)
    return known[0], known.index(history, 1) if history else 0
