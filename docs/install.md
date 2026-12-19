# Installing the open toolchain

The LibreLane target (IHP SG13G2) installs in one step, either as a container image or into a directory on Linux.
Nobody writes store paths or install locations by hand: the toolchain file is generated and checked.

## Docker

```bash
docker build -f docker/Dockerfile -t chipflow-open .
docker run --rm -v "$PWD:/work" chipflow-open chipflow build projects/counter-ihp/chip.toml
```

Inside the image `CHIPFLOW_TOOLCHAIN` points at `/opt/chipflow/librelane-ihp.toml`, so `--toolchain` is optional.
Behind a TLS-intercepting proxy, add `--secret id=ca_bundle,src=<proxy CA>` and the proxy build args.

## Linux with Nix

```bash
scripts/setup-open-toolchain.sh ~/.local/share/chipflow   # needs Nix with flakes
. ~/.local/share/chipflow/env.sh
chipflow build projects/counter-ihp/chip.toml
```

The Dockerfile runs the same script, so both give the same tools.

## What is pinned

| Input | Pin |
|---|---|
| Base image | `nixos/nix:2.34.6` by digest |
| OpenROAD 26Q4 (with OpenSTA), Yosys 0.72, Magic 8.3.711, Netgen 1.5.336, KLayout 0.30.14, Verilator 5.054, Icarus 13.0, Ruby 3.4.13, Python 3.14.10 with tkinter | `nix/flake.lock`: nixpkgs `1e69be93f906` release tarball by NAR hash. These are the exact store paths the counter-ihp reference build ran on |
| LibreLane 3.0.19 and its 28 dependencies | `nix/librelane-requirements.txt`, exact versions with SHA-256 hashes (`pip --require-hashes`). `lln-libparse` has no Python 3.14 wheel and is built with the pinned compiler from the flake |
| IHP-Open-PDK | commit `c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c`, the one LibreLane 3.0.19 pins |

## Commands

- `chipflow pdk list` shows the open PDKs chipflow can install, with their commits.
- `chipflow pdk install ihp-sg13g2 [--prefix DIR]` fetches only the pinned commit (shallow) into
  `DIR/ihp-sg13g2-c4b8b4e5e7a0`, checks the commit, a clean tree and LibreLane's config, and does nothing if it is
  already there. A modified checkout is refused, not repaired.
- `chipflow toolchain init --out FILE --librelane EXE --pdk-root DIR [--tools DIR] [--lib DIR] [--pythonpath DIR]`
  finds every flow tool and Icarus, names any that are missing, and writes the toolchain file.
  Then `chipflow doctor --toolchain FILE` fingerprints everything.

The SCL kit is confidential and is never fetched; its toolchain stays an external installation.

## Limits

- x86-64 Linux only. macOS, Windows (outside WSL) and ARM are not built or tested.
- sky130 and gf180 are accepted by the LibreLane target but have no installer pin yet.
- The image is 7.9 GB (Nix tools closure plus the 1.2 GB PDK checkout); it runs offline once built.

## Results (19 Dec 2026, cloud Linux)

- Setup script into an empty directory on a host with only Nix: about 2 minutes with a warm Nix cache;
  `chipflow doctor` clean; the generated toolchain file holds no store paths. `counter-ihp`: exit 0 in 73 s.
- `docker build` from the Dockerfile: succeeds. `docker run --network none ... chipflow build projects/counter-ihp/chip.toml`:
  exit 0 in 76 s, all 24 required checks PASS.
