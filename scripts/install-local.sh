#!/usr/bin/env bash
# Install the onedir build from scripts/build-binary.sh for this user, safely under a running board.
#
#   scripts/install-local.sh            # build/dist/rota → ~/.local/lib/rota-releases/<stamp>
#
# A running PyInstaller build loads modules lazily from its own directory, so copying over it breaks a board
# that is still open (zlib errors on its next import). Each install gets a fresh release directory and
# ~/.local/lib/rota is a symlink swapped in one rename; running boards keep their old files. The three newest
# releases are kept, and any release a running board uses. Never install under ~/.local/share/rota: that is the account store.
set -euo pipefail
cd "$(dirname "$0")/.."

SRC="build/dist/rota"
[ -x "${SRC}/rota" ] || { echo "no build at ${SRC}; run scripts/build-binary.sh first" >&2; exit 1; }
LIB="${HOME}/.local/lib"
RELEASES="${LIB}/rota-releases"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "${RELEASES}" "${HOME}/.local/bin"
cp -a "${SRC}" "${RELEASES}/${STAMP}"

# A plain directory from an older install becomes a release of its own, so the swap below can be a rename.
if [ -d "${LIB}/rota" ] && [ ! -L "${LIB}/rota" ]; then
  mv "${LIB}/rota" "${RELEASES}/legacy-${STAMP}"
fi
ln -sfn "rota-releases/${STAMP}" "${LIB}/rota.new"
mv -T "${LIB}/rota.new" "${LIB}/rota" 2>/dev/null || mv -fh "${LIB}/rota.new" "${LIB}/rota"  # GNU, else macOS
ln -sfn ../lib/rota/rota "${HOME}/.local/bin/rota"

# Keep the three newest releases, the one just installed, and any that an open board still runs from.
# Each process is read on its own: some readlink builds stop at the first one that belongs to another user.
# Without a readable /proc nobody knows what is in use, so nothing is removed.
in_use="$(for exe in /proc/[0-9]*/exe; do readlink "${exe}" 2>/dev/null || true; done)"
[ -n "${in_use}" ] && ls -1t "${RELEASES}" | tail -n +4 | while read -r old; do
  [ "${old}" = "${STAMP}" ] && continue
  case "${in_use}" in
    *"/rota-releases/${old}/"*) echo "Kept ${old}: a running rota uses it" ;;
    *) rm -rf "${RELEASES:?}/${old}" ;;
  esac
done
echo "Installed ${RELEASES}/${STAMP} → $("${HOME}/.local/bin/rota" --version)"
