#!/usr/bin/env bash
# Build a self-contained --onedir executable bundle with PyInstaller.
#
#   scripts/build-binary.sh            # → build/dist/rota/rota + build/bin/rota symlink
#   PYTHON=3.12 scripts/build-binary.sh
#
# The bundle embeds the interpreter, Textual and the internal provider backends; the target machine needs no Python.
# --onedir avoids extracting 19 MB to /tmp/_MEI* on every invocation; a uv-managed standalone CPython (default 3.13)
# avoids dragging in conda/system ICU/libstdc++.
# --collect-submodules rota keeps the layered packages (engine.registry imports the built-in providers lazily,
# inside registry()) in the bundle even if modulegraph misses a function-level import.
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

# Git Bash on Windows reports /d/a/...; PyInstaller needs a native path (D:/a/...).
ROOT="$(pwd)"
SEP=":"
if command -v cygpath >/dev/null 2>&1; then ROOT="$(cygpath -m "${ROOT}")"; SEP=";"; fi

"${PY}" -m PyInstaller --noconfirm --clean --onedir --name rota \
  --distpath build/dist --workpath build/pyinstaller --specpath build --paths src \
  --collect-all textual \
  --collect-submodules rota \
  --copy-metadata rota \
  --add-data "${ROOT}/LICENSES/antigravity-swap.txt${SEP}LICENSES" \
  --add-data "${ROOT}/LICENSES/ccswap.txt${SEP}LICENSES" \
  "$@" \
  src/rota/__main__.py

mkdir -p build/bin
if [ -x "build/dist/rota/rota" ]; then
  ln -sfn ../dist/rota/rota build/bin/rota
  BIN=build/bin/rota
else
  BIN=build/dist/rota/rota.exe
fi
echo
ls -la "${BIN}"
echo "Smoke test:"
"${BIN}" --version >/dev/null && echo "  --version              OK"
"${BIN}" --demo list >/dev/null && echo "  --demo list            OK"
"${BIN}" add --help >/dev/null && echo "  internal AGY entry     OK"
# Install outside the account store (~/.local/share/rota holds saved logins; never install over it).
echo "Install: rm -rf ~/.local/lib/rota && mkdir -p ~/.local/lib ~/.local/bin && cp -a build/dist/rota ~/.local/lib/rota && ln -sfn ../lib/rota/rota ~/.local/bin/rota"
