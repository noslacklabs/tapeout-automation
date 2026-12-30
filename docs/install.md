# Installing the open toolchain

Use the container image, or install into a directory on Linux with Nix. Nobody writes store paths or install
locations by hand: the toolchain file is generated and checked.

## Container image

There is one image per process, each with the tools, LibreLane and that PDK. It runs offline.
The [quickstart](quickstart.md) shows how to use it.

```bash
docker build -f docker/Dockerfile --build-arg PDK=sky130A -t ghcr.io/noslacklabs/chipauto:sky130a .
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/noslacklabs/chipauto:sky130a chipauto build projects/counter-sky130/chip.toml
```

The images are not published yet, so build the one you need from a checkout, as above. `PDK` is `ihp-sg13g2`
(the default), `sky130A` or `gf180mcuD`. Inside the image `CHIPAUTO_TOOLCHAIN` and `CHIPAUTO_PDK` are set, so
`--toolchain` and `--pdk` are optional. Rootless Podman already maps the container's root to you: leave out `--user`.
Behind a TLS-intercepting proxy, add `--secret id=ca_bundle,src=<proxy CA>` and the proxy build args.

The image holds only the store packages the flow can load or run (`docker/runtime_store.py`), unchanged from the Nix
build. The IHP PDK is stored without its git history and checked against a pinned digest instead.

## Linux with Nix

```bash
scripts/setup-open-toolchain.sh ~/.local/share/chipauto   # needs Nix with flakes
. ~/.local/share/chipauto/env.sh
chipauto build projects/counter-ihp/chip.toml
```

The Dockerfile runs the same script, so both give the same tools.

## More than one process

Name the processes after the directory. The first one becomes the default for `chipauto init`:

```bash
scripts/setup-open-toolchain.sh ~/.local/share/chipauto ihp-sg13g2 sky130A gf180mcuD
```

`chipauto pdk install` adds one later.

## What is pinned

| Input | Pin |
|---|---|
| Base images | `nixos/nix:2.34.6` (build) and `debian:trixie-slim` (final), by digest |
| OpenROAD 26Q4 (with OpenSTA), Yosys 0.72, Magic 8.3.711, Netgen 1.5.336, KLayout 0.30.14, Verilator 5.054, Icarus 13.0, Ruby 3.4.13, Python 3.14.10 with tkinter | `nix/flake.lock`: nixpkgs `1e69be93f906` release tarball by NAR hash |
| LibreLane 3.0.19 and its 28 dependencies | `nix/librelane-requirements.txt`, exact versions with SHA-256 hashes (`pip --require-hashes`). `lln-libparse` has no Python 3.14 wheel and is built with the pinned compiler from the flake |
| IHP SG13G2 | IHP-Open-PDK commit `c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c`, and a digest of its files |
| sky130A, gf180mcuD | open_pdks release archives for `8afc8346a57f` and `54435919abff`, by SHA-256, and a digest of the installed files |

All three PDK versions are the ones LibreLane 3.0.19 pins.

## Commands

- `chipauto pdk list` shows the open PDKs ChipAuto can install, with their versions.
- `chipauto pdk install sky130A [--prefix DIR]` fetches only the pinned version, checks it, and does nothing if it is
  already there. A modified PDK is refused, not repaired. With `--toolchain FILE` it also adds the PDK to that file.
- `chipauto toolchain init --out FILE --librelane EXE --pdk-root DIR [--tools DIR] [--lib DIR] [--pythonpath DIR]`
  finds every flow tool and Icarus, names any that are missing, and writes the toolchain file.
  Then `chipauto doctor --toolchain FILE` fingerprints everything.

## Limits

- x86-64 Linux only. macOS, Windows (outside WSL) and ARM are not built or tested.

## Results (29 December 2026)

Measured with rootless Podman on WSL Ubuntu; the images have not been built with Docker or on GitHub yet.

| Image | Unpacked | Compressed (gzip) | Quickstart in an empty folder, no network | Acceptance inside the image |
|---|---:|---:|---|---|
| `ihp-sg13g2` | 2.61 GB | about 1.03 GB | both chips exit 0 | all cases as expected |
| `sky130a` | 2.32 GB | about 0.76 GB | both chips exit 0 | all cases as expected |
| `gf180mcud` | 2.42 GB | about 0.77 GB | both chips exit 0 | all cases as expected |

The single image before this was 7.9 GB. The acceptance runs had a read-only root file system and no network, and a build
as an ordinary user without a passwd entry also passes. The setup script installs all three processes into an empty
directory in about three and a half minutes with a warm Nix store.
