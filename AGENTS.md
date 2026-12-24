# Notes for coding agents

- Asked to **update rota**, or told that something on the board **looks wrong**? Run `rota doctor --json` (or
  `uv run rota doctor --json` from this checkout) first, then follow [docs/maintenance.md](docs/maintenance.md):
  rules, symptom → cause table, where to look, fix procedure.
- Started by `rota doctor` to fix findings? You are on a fresh branch in a worktree: fix, test, commit. Do not
  push or open the pull request; rota does that after checking your work.
- Noticed something odd that is not your task, or that should not be fixed right away (unsure whether it is a
  fault, or it touches switching, logins or token storage)? Do not fix it on the side: leave a note with
  `rota report "where and what"` (`--feature` for a wish). In a `rota doctor` worktree write `ROTA_NOTES.json` instead.
- Writing or changing board text (labels, alerts, Pulse rows)? Follow section 6 of the same file.
- The extension contract for providers is in [docs/providers.md](docs/providers.md); visual design in
  [docs/design.md](docs/design.md).
- Checks before any commit: `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, and a
  grep of the staged diff for real emails, tokens and client ids. Test values use the 4242 convention.
