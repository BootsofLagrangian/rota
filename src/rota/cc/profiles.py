"""Per-context profile routing; enrollment never changes process-wide environment."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_profile: ContextVar[dict[str, str]] = ContextVar("rota_cc_profile", default={})


def getenv(name: str, default=None):
    return _profile.get().get(name, os.environ.get(name, default))


@contextmanager
def profile_directory(provider: str, directory: Path):
    names = (
        ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR") if provider == "claude" else ("CODEX_HOME",)
    )
    token = _profile.set({**_profile.get(), **dict.fromkeys(names, str(directory))})
    try:
        yield
    finally:
        _profile.reset(token)
