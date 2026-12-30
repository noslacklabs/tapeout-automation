#!/bin/sh
# Install ChipAuto's open toolchain (LibreLane target) into one prefix:
#   setup-open-toolchain.sh [PREFIX] [PDK ...]
# PDK is ihp-sg13g2 (the default), sky130A or gf180mcuD; name several to install several. "none" stops before the PDK.
#   PREFIX/tools         Nix build env pinned by nix/flake.lock (OpenROAD+OpenSTA, Yosys, Magic, Netgen,
#                        KLayout, Verilator, Icarus, Ruby, Python 3.14 with tkinter, git, CA certificates)
#   PREFIX/runtime-libs  libstdc++, expat and zlib for the pip wheels in the venv
#   (a pinned C/C++ compiler is used only while pip installs; it is not kept)
#   PREFIX/venv          LibreLane 3.0.19 and its dependencies, hash-locked (nix/librelane-requirements.txt), and ChipAuto
#   PREFIX/pdks          each PDK at the version LibreLane 3.0.19 pins
#   PREFIX/toolchain.toml, PREFIX/env.sh
# Needs Nix with flakes enabled. Used unchanged by docker/Dockerfile. Re-running reuses what is there.
set -eu
PREFIX=$(mkdir -p "${1:-$HOME/.local/share/chipauto}" && cd "${1:-$HOME/.local/share/chipauto}" && pwd)
[ $# -gt 0 ] && shift
[ $# -gt 0 ] || set -- ihp-sg13g2
REPO=$(cd "$(dirname "$0")/.." && pwd)
NIX="nix --extra-experimental-features nix-command --extra-experimental-features flakes"

echo "== tools (nix/flake.lock)"
$NIX build "path:$REPO/nix#default" -o "$PREFIX/tools"
$NIX build "path:$REPO/nix#runtime-libs" -o "$PREFIX/runtime-libs"
BUILD_TOOLS=$($NIX build --no-link --print-out-paths "path:$REPO/nix#build-tools")

# The tools' own CA bundle unless the caller supplies one (for example a proxy's).
if [ -z "${SSL_CERT_FILE:-}" ]; then
  SSL_CERT_FILE="$PREFIX/tools/etc/ssl/certs/ca-bundle.crt"
fi
export SSL_CERT_FILE GIT_SSL_CAINFO="$SSL_CERT_FILE" PIP_CERT="$SSL_CERT_FILE"

echo "== LibreLane venv"
if [ ! -x "$PREFIX/venv/bin/python" ]; then
  "$PREFIX/tools/bin/python3" -m venv --system-site-packages "$PREFIX/venv"
fi
# lln-libparse builds from source with the pinned compiler, not whatever the host has.
PATH="$BUILD_TOOLS/bin:$PATH" CC=cc CXX=c++ "$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check \
  --require-hashes --no-deps -r "$REPO/nix/librelane-requirements.txt"
"$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check --no-deps "$REPO/tools/chipauto"
SITE=$("$PREFIX/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')

if [ "$1" = none ]; then
  echo "Done: tools and LibreLane in $PREFIX, no PDK."
  exit 0
fi

CHIPAUTO="$PREFIX/venv/bin/chipauto"
export PATH="$PREFIX/tools/bin:$PATH"
FIRST=$1
for PDK in "$@"; do
  echo "== PDK $PDK"
  if [ "$PDK" = "$FIRST" ]; then
    PDK_ROOT=$("$PREFIX/venv/bin/python" -c \
      'import sys; from chipauto.install import PDKS; print(sys.argv[1] + "/" + PDKS[sys.argv[2]].directory)' "$PREFIX/pdks" "$PDK")
    env -u CHIPAUTO_TOOLCHAIN "$CHIPAUTO" pdk install "$PDK" --prefix "$PREFIX/pdks"
    "$CHIPAUTO" toolchain init --force --pdk "$PDK" \
      --out "$PREFIX/toolchain.toml" --librelane "$PREFIX/venv/bin/librelane" --pdk-root "$PDK_ROOT" \
      --tools "$PREFIX/tools/bin" --lib "$PREFIX/runtime-libs/lib" --pythonpath "$SITE"
  else
    "$CHIPAUTO" pdk install "$PDK" --prefix "$PREFIX/pdks" --toolchain "$PREFIX/toolchain.toml"
  fi
done

cat > "$PREFIX/env.sh" <<ENV
# Source this file to use ChipAuto with the open toolchain in $PREFIX.
export PATH="$PREFIX/venv/bin:\$PATH"
export CHIPAUTO_TOOLCHAIN="$PREFIX/toolchain.toml"
export CHIPAUTO_HOME="$PREFIX"
export CHIPAUTO_PDK="$FIRST"
# "chipauto pdk install" downloads with this certificate bundle unless you set your own.
export SSL_CERT_FILE="\${SSL_CERT_FILE:-$PREFIX/tools/etc/ssl/certs/ca-bundle.crt}"
ENV

for PDK in "$@"; do
  echo "== doctor $PDK"
  "$CHIPAUTO" doctor --toolchain "$PREFIX/toolchain.toml" --pdk "$PDK"
done
echo "Done. Run: . $PREFIX/env.sh && chipauto init my-chip --target librelane --pdk $FIRST && chipauto build my-chip/chip.toml"
