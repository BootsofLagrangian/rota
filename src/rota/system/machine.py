"""A name for this machine that says nothing about it."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def machine_id() -> str:
    """Random, and the same for every rota of this user here, whichever data directory it uses: two of them read the
    same transcripts. It stands beside the state directory, which may still have to be moved to its name."""
    file = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "rota-machine-id"
    try:
        if known := file.read_text().strip():
            return known
    except OSError:
        pass
    file.parent.mkdir(parents=True, exist_ok=True)
    mine = secrets.token_hex(8)
    draft = file.with_name(f"{file.name}.{mine}")
    draft.write_text(mine)
    try:
        os.link(draft, file)  # of two that start at the same moment one wins
    except FileExistsError:
        pass
    finally:
        draft.unlink()
    return file.read_text().strip()
