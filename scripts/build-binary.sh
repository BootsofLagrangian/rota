#!/usr/bin/env bash
# Build a self-contained single-file executable with PyInstaller.
#
#   scripts/build-binary.sh            # → build/bin/auth-monitor  (auth-monitor.exe on Windows)
#   PYTHON=3.12 scripts/build-binary.sh
#
# The binary embeds the interpreter, Textual, CCSwap and antigravity-swap; the target machine needs no Python.
# A uv-managed standalone CPython (default 3.13) is used on purpose: conda/system interpreters drag in
# ICU/libstdc++ and roughly triple the binary size and the one-file extraction time at start-up.
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-3.13}"
VENV="build/venv-${PYTHON}"

uv python install "${PYTHON}" >/dev/null
[ -x "${VENV}/bin/python" ] || [ -x "${VENV}/Scripts/python.exe" ] || uv venv --python "${PYTHON}" "${VENV}" >/dev/null
PY="${VENV}/bin/python"; [ -x "${PY}" ] || PY="${VENV}/Scripts/python.exe"

# Pinned dependency set straight from uv.lock, then the project itself.
uv export --group dev --no-emit-project --no-hashes -o build/requirements-build.txt >/dev/null
uv pip install --python "${PY}" -q -r build/requirements-build.txt .

"${PY}" -m PyInstaller --noconfirm --clean --onefile --name auth-monitor \
  --distpath build/bin --workpath build/pyinstaller --specpath build --paths src \
  --collect-all textual --collect-all claude_swap --collect-all antigravity_swap \
  --collect-all keyring --collect-all truststore \
  --copy-metadata ccswap --copy-metadata antigravity-swap --copy-metadata auth-monitor \
  --hidden-import antigravity_swap.cli --hidden-import claude_swap.switcher \
  --hidden-import claude_swap.codex --hidden-import claude_swap.json_output \
  "$@" \
  src/auth_monitor/__main__.py

BIN=build/bin/auth-monitor; [ -x "${BIN}" ] || BIN=build/bin/auth-monitor.exe
echo
ls -la "${BIN}"
echo "Smoke test:"
"${BIN}" --demo list >/dev/null && echo "  --demo list            OK"
"${BIN}" --run-antigravity-swap --version >/dev/null && echo "  embedded aswap entry   OK"
echo "Install: cp ${BIN} ~/.local/bin/auth-monitor"
