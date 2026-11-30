"""The Provider protocol every built-in or plugin backend implements."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .models import ProviderState, SwitchResult

if TYPE_CHECKING:
    from pathlib import Path


class Provider(Protocol):
    id: str
    title: str

    def collect(self) -> ProviderState: ...
    def switch(self, slot: str) -> SwitchResult: ...

    # Optional enrolment contract (used by the board's "add account" flow):
    # `enroll_login(workdir)` returns (argv, extra_env) for an interactive login that writes ONLY into
    # `workdir`, or None when no interactive step is needed. `enroll_register(workdir)` stores that login in
    # the account store and returns a one-line message. The user's active login is never touched.
    def enroll_login(self, workdir: Path) -> tuple[list[str], dict[str, str]] | None: ...
    def enroll_register(self, workdir: Path) -> str: ...
