# Notes for coding agents

- Asked to **update rota**, or told that something on the board **looks wrong**? Follow
  [docs/maintenance.md](docs/maintenance.md): rules, symptom → cause table, where to look, fix procedure.
- Writing or changing board text (labels, alerts, Pulse rows)? Follow section 6 of the same file.
- The extension contract for providers is in [docs/providers.md](docs/providers.md); visual design in
  [docs/design.md](docs/design.md).
- Checks before any commit: `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, and a
  grep of the staged diff for real emails, tokens and client ids. Test values use the 4242 convention.
