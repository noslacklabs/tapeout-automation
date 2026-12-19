#!/bin/sh
# Install chipflow's open toolchain (LibreLane target, IHP SG13G2) into one prefix:
#   PREFIX/tools         Nix build env pinned by nix/flake.lock (OpenROAD+OpenSTA, Yosys, Magic, Netgen,
#                        KLayout, Verilator, Icarus, Ruby, Python 3.14 with tkinter, git, CA certificates)
#   PREFIX/runtime-libs  libstdc++, expat and zlib for the pip wheels in the venv
#   (a pinned C/C++ compiler is used only while pip installs; it is not kept)
#   PREFIX/venv          LibreLane 3.0.19 and its dependencies, hash-locked (nix/librelane-requirements.txt), and chipflow
#   PREFIX/pdks          IHP-Open-PDK at the commit LibreLane 3.0.19 pins
#   PREFIX/librelane-ihp.toml, PREFIX/env.sh
# Needs Nix with flakes enabled. Used unchanged by docker/Dockerfile. Re-running reuses what is there.
set -eu
PREFIX=$(mkdir -p "${1:-$HOME/.local/share/chipflow}" && cd "${1:-$HOME/.local/share/chipflow}" && pwd)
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
"$PREFIX/venv/bin/python" -m pip install -q --disable-pip-version-check --no-deps "$REPO/tools/chipflow"
SITE=$("$PREFIX/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')

echo "== PDK"
PATH="$PREFIX/tools/bin:$PATH" "$PREFIX/venv/bin/chipflow" pdk install ihp-sg13g2 --prefix "$PREFIX/pdks"
PDK_ROOT=$(PATH="$PREFIX/tools/bin:$PATH" "$PREFIX/venv/bin/python" -c \
  'import sys; from chipflow.install import PDKS; print(sys.argv[1] + "/" + PDKS["ihp-sg13g2"].directory)' "$PREFIX/pdks")

echo "== toolchain file"
PATH="$PREFIX/tools/bin:$PATH" "$PREFIX/venv/bin/chipflow" toolchain init --force \
  --out "$PREFIX/librelane-ihp.toml" --librelane "$PREFIX/venv/bin/librelane" --pdk-root "$PDK_ROOT" \
  --tools "$PREFIX/tools/bin" --lib "$PREFIX/runtime-libs/lib" --pythonpath "$SITE"

cat > "$PREFIX/env.sh" <<ENV
# Source this file to use chipflow with the open toolchain in $PREFIX.
export PATH="$PREFIX/venv/bin:\$PATH"
export CHIPFLOW_TOOLCHAIN="$PREFIX/librelane-ihp.toml"
ENV

echo "== doctor"
PATH="$PREFIX/tools/bin:$PATH" "$PREFIX/venv/bin/chipflow" doctor --toolchain "$PREFIX/librelane-ihp.toml" --pdk ihp-sg13g2
echo "Done. Run: . $PREFIX/env.sh && chipflow build projects/counter-ihp/chip.toml"
