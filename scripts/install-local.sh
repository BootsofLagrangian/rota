#!/usr/bin/env bash
# Install the onedir build from scripts/build-binary.sh for this user, safely under a running board.
#
#   scripts/install-local.sh            # build/dist/rota → ~/.local/lib/rota-releases/<stamp>
#
# A running PyInstaller build loads modules lazily from its own directory, so copying over it breaks a board
# that is still open (zlib errors on its next import). Each install gets a fresh release directory and
# ~/.local/lib/rota is a symlink swapped in one rename; running boards keep their old files. The three newest
# releases are kept. Never install under ~/.local/share/rota: that is the account store.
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
mv -T "${LIB}/rota.new" "${LIB}/rota"
ln -sfn ../lib/rota/rota "${HOME}/.local/bin/rota"

# Keep the three newest releases; never remove the one just installed.
ls -1t "${RELEASES}" | tail -n +4 | while read -r old; do
  [ "${old}" = "${STAMP}" ] || rm -rf "${RELEASES:?}/${old}"
done
echo "Installed ${RELEASES}/${STAMP} → $("${HOME}/.local/bin/rota" --version)"
