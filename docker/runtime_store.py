#!/usr/bin/env python3
"""Copy the part of a Nix closure that the flow's programs can load or run; used by docker/Dockerfile.

    runtime_store.py --out /out --tools /opt/chipauto/tools --lib /opt/chipauto/runtime-libs --also /opt/chipauto/venv

The closure of the tools is 3.4 GB, and half of it is build inputs and desktop software (a C++ compiler, speech
synthesis, video codecs) that Nix keeps because some file mentions it. This keeps a package only when a program the
flow runs needs it: through the dynamic loader (NEEDED entries found on the RUNPATH), a script's or wrapper's
"#!" line and the programs it starts, or a Python path entry. Packages are kept whole, minus headers, manuals and
Python's own tests, so no binary changes and ChipAuto's tool hashes stay the same.

Something loaded in another way would be missed, so the image is accepted only after full builds inside it
(docs/install.md).
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

STORE = "/nix/store/"
PROGRAMS = ("yosys", "yosys-abc", "openroad", "sta", "magic", "netgen", "klayout", "verilator", "ruby",
            "iverilog", "vvp", "python3")
BUILD_HELPERS = {"yosys-config"}   # compiles Yosys plugins; the only thing here that names a C++ compiler
DROP_DIRS = {"include", "share/doc", "share/man", "share/info", "share/gtk-doc", "lib/pkgconfig", "lib/cmake"}
STORE_PATH = re.compile(rb"/nix/store/[a-z0-9]{32}-[A-Za-z0-9+._?=-]+")
# In a script or compiled wrapper: a program it starts, or a directory it adds to a search path for code.
CODE_REFERENCE = re.compile(rb"/nix/store/[a-z0-9]{32}-[A-Za-z0-9+._?=-]+/(?:bin|lib/python3[0-9.]*/site-packages)\b[^\s\"':;\0]*")


def package(path: str) -> str:
    return "/".join(path.split("/")[:4])


def is_elf(path: str) -> bool:
    with open(path, "rb") as handle:
        return handle.read(4) == b"\x7fELF"


def loaded(readelf: str, path: str) -> list[str]:
    """Files the dynamic loader opens for ``path``, by its RUNPATH; the program interpreter included."""
    text = subprocess.run([readelf, "-ld", path], capture_output=True, text=True).stdout
    dirs = [d.replace("$ORIGIN", os.path.dirname(path)) for m in re.findall(r"(?:RUNPATH|RPATH).*\[(.*?)\]", text) for d in m.split(":")]
    found = re.findall(r"interpreter: (/nix/store/[^\]]+)\]", text)
    for name in re.findall(r"NEEDED.*\[(.*?)\]", text):
        found += [p for p in (os.path.join(d, name) for d in dirs) if os.path.exists(p)][:1]
    return found


def references(path: str) -> list[str]:
    """Programs and Python directories named by a script or a small compiled wrapper."""
    data = Path(path).read_bytes()
    return [m.decode() for m in CODE_REFERENCE.findall(data)]


def needed(readelf: str, starts: list[str]) -> set[str]:
    packages: set[str] = set()
    seen: set[str] = set()
    stack = list(starts)
    while stack:
        path = os.path.realpath(stack.pop())
        if path in seen or not os.path.exists(path) or os.path.basename(path) in BUILD_HELPERS:
            continue
        seen.add(path)
        if path.startswith(STORE):
            packages.add(package(path))
        if os.path.isdir(path):  # a package of ours or a Python directory: everything in it may be loaded
            for folder, _, files in os.walk(path):
                stack += [os.path.join(folder, f) for f in files if f.endswith(".so") or ".so." in f or os.access(os.path.join(folder, f), os.X_OK)]
            continue
        if is_elf(path):
            stack += loaded(readelf, path)
            if os.path.getsize(path) > 200_000 or "/bin/" not in path:
                continue
        elif os.path.getsize(path) > 2_000_000 or not (os.access(path, os.X_OK) or path.endswith(".sh")):
            continue
        stack += references(path)
    return packages


def copy(source: str, out: Path) -> int:
    """Copy one package without headers, manuals and Python's tests; return the bytes of the copied files."""
    total = 0

    def skip(folder: str, names: list[str]) -> set[str]:
        rel = os.path.relpath(folder, source)
        gone = {n for n in names if n in BUILD_HELPERS or os.path.normpath(os.path.join(rel, n)) in DROP_DIRS}
        if re.fullmatch(r"lib/python3\.\d+", rel):
            gone |= {n for n in names if n in ("test", "idlelib", "ensurepip") or n.startswith("config-3")}
        gone |= {n for n in names if n.endswith((".opt-1.pyc", ".opt-2.pyc")) or (n.endswith(".a") and rel.startswith("lib"))}
        return gone

    target = out / source.lstrip("/")
    if os.path.isdir(source) and not os.path.islink(source):
        shutil.copytree(source, target, symlinks=True, ignore=skip)
        for folder, _, files in os.walk(target):
            total += sum(os.lstat(os.path.join(folder, f)).st_size for f in files)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
        total = os.lstat(target).st_size
    return total


def share_duplicates(folder: Path) -> int:
    """Hard-link identical large files (Yosys ships its ABC twice, BLAS its library); return the bytes saved."""
    first: dict[tuple[int, str], str] = {}
    saved = 0
    for where, _, files in os.walk(folder):
        for name in files:
            path = os.path.join(where, name)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size < 1_000_000 or info.st_nlink > 1:
                continue
            with open(path, "rb") as handle:
                key = (info.st_mode, hashlib.file_digest(handle, "sha256").hexdigest())
            if key in first:
                os.chmod(where, 0o755)
                os.unlink(path)
                os.link(first[key], path)
                saved += info.st_size
            else:
                first[key] = path
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="the copy goes to OUT/nix/store")
    parser.add_argument("--tools", required=True, help="the Nix build env with the tools (a link into the store)")
    parser.add_argument("--lib", required=True, help="the runtime libraries (a link into the store)")
    parser.add_argument("--also", action="append", default=[], help="a directory outside the store whose files use it")
    parser.add_argument("--readelf", default="readelf")
    args = parser.parse_args()
    env = os.path.realpath(args.tools)
    programs = [os.path.join(env, "bin", p) for p in PROGRAMS]
    missing = [p for p in programs if not os.path.exists(p)]
    if missing:
        print("missing programs: " + ", ".join(missing), file=sys.stderr)
        return 1
    # The tools' own packages count whole (plugins, helper programs), the rest only as far as they are loaded.
    own = [package(os.path.realpath(p)) for p in programs]
    bundle = os.path.realpath(os.path.join(env, "etc/ssl/certs/ca-bundle.crt"))
    packages = needed(args.readelf, [*programs, *own, os.path.realpath(args.lib), bundle, *args.also]) | {env}
    total = 0
    for item in sorted(packages):
        size = copy(item, args.out)
        total += size
        if size > 20e6:
            print(f"{size / 1e6:8.1f} MB  {item[44:]}")
    saved = share_duplicates(args.out)
    for folder, _, files in os.walk(args.out / env.lstrip("/")):  # links to packages that were left out
        os.chmod(folder, 0o755)
        for name in files:
            link = os.path.join(folder, name)
            if os.path.islink(link) and not os.path.lexists(args.out / os.readlink(link).lstrip("/")):
                os.unlink(link)
    print(f"{len(packages)} packages, {(total - saved) / 1e6:.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
