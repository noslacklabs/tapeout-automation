"""Installers for open inputs: a pinned open PDK and a LibreLane toolchain file.

``chipauto pdk install`` fetches exactly one pinned version of an open PDK, checks it
and adds it to the toolchain file; ``chipauto toolchain init`` finds the tools and writes the toolchain
TOML, so nobody has to copy store paths or install locations by hand.
Confidential kits (SCL) are never fetched: they stay an external installation.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
from typing import BinaryIO, Callable, Iterator, Sequence
import urllib.request

from chipauto.targets.librelane.pdks import PDKS, PdkSource, ReleaseSource, by_digest, config_file, tree_digest
from chipauto.targets.librelane.toolchain import FLOW_TOOLS, SIMULATION_TOOLS, ToolchainError, load_toolchain


class InstallError(RuntimeError):
    pass


LIBRELANE_VERSION = "3.0.19"

Runner = Callable[..., subprocess.CompletedProcess]


def _git(git: str, args: Sequence[str], runner: Runner, cwd: Path | None = None) -> str:
    done = runner([git, *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise InstallError(f"git {' '.join(args)} failed ({done.returncode}): {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def check_pdk(root: Path, source: PdkSource, git: str = "git", runner: Runner = subprocess.run) -> list[str]:
    """Problems with an installed PDK; empty when it is the pinned version, unmodified, with LibreLane's config."""
    if by_digest(root, source):
        if config_file(root, source.name) is None:
            return [f"{root} has no LibreLane configuration for {source.name}"]
        digest = tree_digest(root / source.name)
        return [] if digest == source.tree_sha256 else [
            f"{root / source.name} differs from the pinned release (tree {digest}, expected {source.tree_sha256})"]
    problems = []
    try:
        head = _git(git, ["-C", str(root), "rev-parse", "HEAD"], runner)
        if head != source.commit:
            problems.append(f"{root} is at {head}, expected {source.commit}")
        if _git(git, ["-C", str(root), "status", "--porcelain", "--untracked-files=no"], runner):
            problems.append(f"{root} has local modifications")
    except InstallError as error:
        problems.append(str(error))
    if config_file(root, source.name) is None:
        problems.append(f"{root} has no LibreLane configuration for {source.name}")
    return problems


def install_pdk(name: str, prefix: Path, git: str = "git", runner: Runner = subprocess.run,
                log: Callable[[str], None] = print) -> Path:
    """Fetch the pinned version into ``prefix/<name>-<commit12>`` (idempotent) and return its root."""
    if name not in PDKS:
        raise InstallError(f"unknown open PDK {name!r}; available: {', '.join(sorted(PDKS))}")
    source = PDKS[name]
    prefix = Path(prefix).expanduser().resolve()
    root = prefix / source.directory
    if root.exists():
        problems = check_pdk(root, source, git, runner)
        if problems:
            raise InstallError("existing installation is not usable: " + "; ".join(problems) +
                               f". Move {root} aside and run again.")
        log(f"{name} already installed at {root}")
        return root
    prefix.mkdir(parents=True, exist_ok=True)
    partial = prefix / f".{source.directory}.partial"
    if partial.exists():  # an interrupted earlier run of this installer; it only ever holds our checkout
        remove_tree(partial)
    partial.mkdir()
    log(f"fetching {source.url} at {source.commit} (pinned by {source.pinned_by})")
    if isinstance(source, ReleaseSource):
        for name_, digest in source.archives:
            log(f"  {name_}")
            _unpack(_download(f"{source.url}/{name_}", partial / name_, digest), partial, source.name)
            (partial / name_).unlink()
    else:
        _checkout(source, partial, git, runner)
    problems = check_pdk(partial, source, git, runner)
    if problems:
        raise InstallError("the fetched PDK failed its check: " + "; ".join(problems))
    partial.rename(root)
    log(f"{name} installed at {root}")
    return root


def _checkout(source: PdkSource, folder: Path, git: str, runner: Runner) -> None:
    _git(git, ["init", "-q"], runner, folder)
    _git(git, ["remote", "add", "origin", source.url], runner, folder)
    _git(git, ["fetch", "-q", "--depth", "1", "origin", source.commit], runner, folder)
    _git(git, ["-c", "advice.detachedHead=false", "checkout", "-q", "--detach", "FETCH_HEAD"], runner, folder)


def _download(url: str, out: Path, sha256: str) -> Path:
    """Save ``url`` and check it; a file with another hash is deleted before anything reads it."""
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as reply, out.open("wb") as handle:
            while block := reply.read(1 << 20):
                digest.update(block)
                handle.write(block)
    except OSError as error:  # URLError, HTTPError and timeouts are OSErrors
        raise InstallError(f"download failed: {url}: {error}") from error
    if digest.hexdigest() != sha256:
        out.unlink()
        raise InstallError(f"{url}: SHA-256 is {digest.hexdigest()}, expected {sha256}")
    return out


@contextmanager
def _zstd_stream(archive: Path) -> Iterator[BinaryIO]:
    """Decompress with Python's own zstd (3.14) or the zstd program."""
    try:
        from compression import zstd
    except ImportError:
        program = shutil.which("zstd")
        if program is None:
            raise InstallError("unpacking this PDK needs Python 3.14 or the zstd program") from None
        with subprocess.Popen([program, "-dcq", str(archive)], stdout=subprocess.PIPE) as process:
            yield process.stdout
            process.stdout.read()
        if process.returncode:
            raise InstallError(f"zstd could not read {archive.name}")
    else:
        with zstd.open(archive) as handle:
            yield handle


def _unpack(archive: Path, folder: Path, variant: str) -> None:
    """Unpack only ``variant/`` from an open_pdks archive, which also holds the PDK's other variants."""
    try:
        with _zstd_stream(archive) as stream, tarfile.open(fileobj=stream, mode="r|") as tar:
            tar.extractall(folder, members=(m for m in tar if m.name.removeprefix("./").startswith(f"{variant}/")),
                           filter="data")
    except (tarfile.TarError, EOFError) as error:
        raise InstallError(f"{archive.name}: {error}") from error


def register_pdk(toolchain: Path, name: str, root: Path) -> bool:
    """Add an installed PDK to a toolchain file. False when the file already has it."""
    source = PDKS[name]
    try:
        known = load_toolchain(toolchain)
    except ToolchainError as error:
        raise InstallError(f"{toolchain}: {error}") from error
    entry = known.more_pdks.get(name) or ((known.pdk_root, known.pdk_commit)
                                          if known.pdk_root.name == source.directory else None)
    if entry == (root, source.commit):
        return False
    if entry is not None:
        raise InstallError(f"{toolchain} already has {name} at {entry[0]}; edit that table to use {root}")
    text = toolchain.read_text(encoding="utf-8").rstrip("\n")
    text += f"\n\n[pdks.{_quote(name)}]\nroot = {_quote(str(root))}\ncommit = {_quote(source.commit)}\n"
    tomllib.loads(text)
    toolchain.write_text(text, encoding="utf-8")
    return True


def remove_tree(path: Path) -> None:
    """shutil.rmtree that also removes git's read-only object files on Windows."""
    def retry(func, name, _):
        os.chmod(name, stat.S_IWRITE)
        func(name)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def _find(tool: str, dirs: Sequence[str]) -> str | None:
    found = shutil.which(tool, path=os.pathsep.join(dirs))
    return str(Path(found).absolute()) if found else None


def _toml_list(items: Sequence[str]) -> str:
    return "[" + ", ".join(_quote(i) for i in items) + "]"


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def toolchain_text(librelane: Path, pdk_root: Path, pdk_commit: str, search: Sequence[str],
                   lib_dirs: Sequence[str], python_path: Sequence[str], simulators: dict[str, str]) -> str:
    lines = [
        "# Written by `chipauto toolchain init`; check it with `chipauto doctor`.",
        "schema_version = 1",
        'kind = "librelane"',
        "",
        "[librelane]",
        f"executable = {_quote(str(librelane))}",
        f"version = {_quote(LIBRELANE_VERSION)}",
        "",
        "[pdk]",
        f"root = {_quote(str(pdk_root))}",
        f"commit = {_quote(pdk_commit)}",
        "",
        "[environment]",
        f"path = {_toml_list(search)}",
        f"ld_library_path = {_toml_list(lib_dirs)}",
        f"pythonpath = {_toml_list(python_path)}",
    ]
    if simulators:
        lines += ["", "[simulator]", *(f"{n} = {_quote(simulators[n])}" for n in SIMULATION_TOOLS)]
    return "\n".join(lines) + "\n"


def init_toolchain(out: Path, librelane: Path, pdk_root: Path, tool_dirs: Sequence[str] = (),
                   lib_dirs: Sequence[str] = (), python_path: Sequence[str] = (), pdk: str = "ihp-sg13g2",
                   force: bool = False, git: str = "git", runner: Runner = subprocess.run) -> str:
    """Find every flow tool and write a LibreLane toolchain file; raise InstallError listing what is missing."""
    out = Path(out).absolute()
    if out.exists() and not force:
        raise InstallError(f"{out} exists; pass --force to replace it")
    librelane = Path(librelane).absolute()
    if not (librelane.is_file() and os.access(librelane, os.X_OK)):
        raise InstallError(f"LibreLane executable not found: {librelane}")
    pdk_root = Path(pdk_root).expanduser().resolve()
    source = PDKS.get(pdk)
    if source is None:
        raise InstallError(f"unknown open PDK {pdk!r}")
    problems = check_pdk(pdk_root, source, git, runner)
    if problems:
        raise InstallError("; ".join(problems))
    dirs = list(tool_dirs) or os.environ.get("PATH", "").split(os.pathsep)
    found = {tool: _find(tool, dirs) for tool in (*FLOW_TOOLS, *SIMULATION_TOOLS)}
    missing = sorted(t for t, p in found.items() if p is None and t not in SIMULATION_TOOLS)
    if missing:
        raise InstallError(f"not found on {'--tools' if tool_dirs else 'PATH'}: {', '.join(missing)}")
    # LibreLane's own bin first: its python3 runs the KLayout report scripts.
    search = list(dict.fromkeys([str(librelane.parent),
                                 *(str(Path(found[t]).parent) for t in FLOW_TOOLS), "/usr/bin", "/bin"]))
    simulators = {t: found[t] for t in SIMULATION_TOOLS} if all(found[t] for t in SIMULATION_TOOLS) else {}
    text = toolchain_text(librelane, pdk_root, source.commit, search, [str(Path(d).absolute()) for d in lib_dirs],
                          [str(Path(d).absolute()) for d in python_path], simulators)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return text
