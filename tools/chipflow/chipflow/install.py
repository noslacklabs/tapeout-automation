"""Installers for open inputs: a pinned open PDK and a LibreLane toolchain file.

``chipflow pdk install`` fetches exactly one commit of an open PDK repository and
checks it; ``chipflow toolchain init`` finds the tools and writes the toolchain
TOML, so nobody has to copy store paths or install locations by hand.
Confidential kits (SCL) are never fetched: they stay an external installation.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import Callable, Sequence

from chipflow.targets.librelane.toolchain import FLOW_TOOLS, SIMULATION_TOOLS


class InstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class PdkSource:
    name: str
    url: str
    commit: str
    pinned_by: str

    @property
    def directory(self) -> str:
        return f"{self.name}-{self.commit[:12]}"


# The commit LibreLane 3.0.19 pins in librelane/pdk_hashes.yaml. Newer IHP commits rename
# variables (CELL_LIBS) that 3.0.19 does not read.
PDKS = {
    "ihp-sg13g2": PdkSource("ihp-sg13g2", "https://github.com/IHP-GmbH/IHP-Open-PDK.git",
                            "c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c", "LibreLane 3.0.19 pdk_hashes.yaml"),
}
LIBRELANE_VERSION = "3.0.19"

Runner = Callable[..., subprocess.CompletedProcess]


def _git(git: str, args: Sequence[str], runner: Runner, cwd: Path | None = None) -> str:
    done = runner([git, *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise InstallError(f"git {' '.join(args)} failed ({done.returncode}): {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def check_pdk(root: Path, source: PdkSource, git: str = "git", runner: Runner = subprocess.run) -> list[str]:
    """Problems with a checkout; empty when it is the pinned commit, clean, with LibreLane's config."""
    problems = []
    try:
        head = _git(git, ["-C", str(root), "rev-parse", "HEAD"], runner)
        if head != source.commit:
            problems.append(f"{root} is at {head}, expected {source.commit}")
        if _git(git, ["-C", str(root), "status", "--porcelain", "--untracked-files=no"], runner):
            problems.append(f"{root} has local modifications")
    except InstallError as error:
        problems.append(str(error))
    if not (root / source.name / "libs.tech" / "librelane" / "config.tcl").is_file():
        problems.append(f"{root} has no LibreLane configuration for {source.name}")
    return problems


def install_pdk(name: str, prefix: Path, git: str = "git", runner: Runner = subprocess.run,
                log: Callable[[str], None] = print) -> Path:
    """Fetch the pinned commit into ``prefix/<name>-<commit12>`` (idempotent) and return its root."""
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
    _git(git, ["init", "-q"], runner, partial)
    _git(git, ["remote", "add", "origin", source.url], runner, partial)
    _git(git, ["fetch", "-q", "--depth", "1", "origin", source.commit], runner, partial)
    _git(git, ["-c", "advice.detachedHead=false", "checkout", "-q", "--detach", "FETCH_HEAD"], runner, partial)
    problems = check_pdk(partial, source, git, runner)
    if problems:
        raise InstallError("fetched checkout failed its check: " + "; ".join(problems))
    partial.rename(root)
    log(f"{name} installed at {root}")
    return root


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
        "# Written by `chipflow toolchain init`; check it with `chipflow doctor`.",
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
