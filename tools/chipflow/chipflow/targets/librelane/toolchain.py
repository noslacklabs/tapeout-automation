"""LibreLane toolchain description and fingerprinting.

The toolchain file gives the LibreLane executable, the exact PDK checkout and
the complete environment the flow runs in. Nothing is discovered from the
caller's PATH: LibreLane finds Yosys, OpenROAD, Magic, Netgen, KLayout,
Verilator, Ruby and OpenSTA only through the configured search path, and each is fingerprinted.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib
from typing import Any

from chipflow.runner.execution import sha256_file

FLOW_TOOLS = {
    # tool: (version arguments, stdin)
    "yosys": (("-V",), None),
    "openroad": (("-version",), None),
    "magic": (("--version",), None),
    "netgen": (("-batch",), "exit\n"),
    "klayout": (("-v",), None),
    "verilator": (("--version",), None),
    "ruby": (("--version",), None),
    "sta": (("-version",), None),
}
SIMULATION_TOOLS = ("iverilog", "vvp")


class ToolchainError(ValueError):
    pass


def _table(value: Any, label: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ToolchainError(f"{label} must be a table")
    if value.keys() - allowed or required - value.keys():
        raise ToolchainError(f"{label}: unknown keys {sorted(value.keys() - allowed)}; missing keys {sorted(required - value.keys())}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\0\r\n"):
        raise ToolchainError(f"{label} must be a nonempty single-line string")
    return value


def _paths(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ToolchainError(f"{label} must be an array of absolute paths")
    result = tuple(_text(v, f"{label}[{i}]") for i, v in enumerate(value))
    for item in result:
        if not Path(item).is_absolute() or os.pathsep in item:
            raise ToolchainError(f"{label}: {item!r} must be an absolute path")
    return result


@dataclass(frozen=True)
class LibreLaneToolchain:
    path: Path
    executable: Path
    version: str
    pdk_root: Path
    pdk_commit: str
    search_path: tuple[str, ...]
    library_path: tuple[str, ...]
    python_path: tuple[str, ...]
    simulators: dict[str, Path]

    @property
    def env(self) -> dict[str, str]:
        """The flow's whole environment; only locale and home come from the caller."""
        env = {"PATH": os.pathsep.join(self.search_path), "PDK_ROOT": str(self.pdk_root),
               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": os.environ.get("HOME", "/tmp")}
        if self.library_path:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(self.library_path)
        if self.python_path:
            env["PYTHONPATH"] = os.pathsep.join(self.python_path)
        for name in ("SSL_CERT_FILE", "TMPDIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        return env

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return {k: (str(v) if isinstance(v, Path) else {n: str(p) for n, p in v.items()} if isinstance(v, dict) else v)
                for k, v in data.items()}


def load_toolchain(path: Path | str) -> LibreLaneToolchain:
    path = Path(path).resolve()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as error:
        raise ToolchainError(f"toolchain file not found: {path}") from error
    except tomllib.TOMLDecodeError as error:
        raise ToolchainError(f"invalid TOML: {error}") from error
    _table(raw, "toolchain", {"schema_version", "kind", "librelane", "pdk", "environment", "simulator"},
           {"schema_version", "kind", "librelane", "pdk", "environment"})
    if raw["schema_version"] != 1 or raw["kind"] != "librelane":
        raise ToolchainError("toolchain: schema_version must be 1 and kind 'librelane'")
    ll = _table(raw["librelane"], "librelane", {"executable", "version"}, {"executable", "version"})
    pdk = _table(raw["pdk"], "pdk", {"root", "commit"}, {"root", "commit"})
    env = _table(raw["environment"], "environment", {"path", "ld_library_path", "pythonpath"}, {"path"})
    commit = _text(pdk["commit"], "pdk.commit")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ToolchainError("pdk.commit must be a full 40-character git commit")
    simulators = {}
    if "simulator" in raw:
        sim = _table(raw["simulator"], "simulator", set(SIMULATION_TOOLS), set(SIMULATION_TOOLS))
        simulators = {name: Path(_text(sim[name], f"simulator.{name}")) for name in SIMULATION_TOOLS}
    executable = Path(_text(ll["executable"], "librelane.executable"))
    pdk_root = Path(_text(pdk["root"], "pdk.root"))
    for label, item in (("librelane.executable", executable), ("pdk.root", pdk_root), *((f"simulator.{n}", p) for n, p in simulators.items())):
        if not item.is_absolute():
            raise ToolchainError(f"{label} must be an absolute path")
    return LibreLaneToolchain(path, executable, _text(ll["version"], "librelane.version"), pdk_root, commit,
                              _paths(env["path"], "environment.path"), _paths(env.get("ld_library_path", []), "environment.ld_library_path"),
                              _paths(env.get("pythonpath", []), "environment.pythonpath"), simulators)


def _run(argv: list[str], env: dict[str, str], stdin: str | None = None, timeout: float = 60) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, f"{type(error).__name__}: {error}"
    return done.returncode, (done.stdout + done.stderr)


def fingerprint(toolchain: LibreLaneToolchain, pdk: str, need_simulator: bool = False) -> dict[str, Any]:
    """Check every configured input; return a report with ``errors`` empty only on success."""
    errors: list[str] = []
    env = toolchain.env
    report: dict[str, Any] = {"toolchain": toolchain.to_dict(), "tools": {}, "pdk": {}}

    if not (toolchain.executable.is_file() and os.access(toolchain.executable, os.X_OK)):
        errors.append(f"LibreLane executable missing or not executable: {toolchain.executable}")
    else:
        code, text = _run([str(toolchain.executable), "--version"], env)
        first = text.strip().splitlines()[0] if text.strip() else ""
        report["librelane"] = {"version_output": first, "sha256": sha256_file(toolchain.executable)}
        if code != 0 or first != f"LibreLane v{toolchain.version}":
            errors.append(f"LibreLane version: expected 'LibreLane v{toolchain.version}', got {first!r} (exit {code})")

    search = os.pathsep.join(toolchain.search_path)
    for tool, (args, stdin) in FLOW_TOOLS.items():
        found = shutil.which(tool, path=search)
        if not found:
            errors.append(f"{tool} not found on the configured environment.path")
            continue
        resolved = Path(found).resolve()
        code, text = _run([found, *args], env, stdin)
        line = next((l.strip() for l in text.splitlines() if l.strip() and not l.lower().startswith("warning")), "")
        report["tools"][tool] = {"path": found, "resolved": str(resolved), "sha256": sha256_file(resolved), "version": line}
        if not line or (code != 0 and tool != "netgen"):
            errors.append(f"{tool} did not report a version (exit {code})")

    if need_simulator:
        if not toolchain.simulators:
            errors.append("project declares rtl_tests but the toolchain has no [simulator] table")
        for name, path in toolchain.simulators.items():
            if not (path.is_file() and os.access(path, os.X_OK)):
                errors.append(f"simulator.{name} missing or not executable: {path}")
            else:
                report["tools"][name] = {"path": str(path), "sha256": sha256_file(path.resolve())}

    pdk_config = toolchain.pdk_root / pdk / "libs.tech" / "librelane" / "config.tcl"
    code, head = _run(["git", "-C", str(toolchain.pdk_root), "rev-parse", "HEAD"], env)
    head = head.strip()
    code2, dirty = _run(["git", "-C", str(toolchain.pdk_root), "status", "--porcelain", "--untracked-files=no"], env)
    report["pdk"] = {"root": str(toolchain.pdk_root), "name": pdk, "head": head, "clean": code2 == 0 and not dirty.strip()}
    if code != 0 or head != toolchain.pdk_commit:
        errors.append(f"PDK checkout is at {head!r}, toolchain pins {toolchain.pdk_commit}")
    if code2 != 0 or dirty.strip():
        errors.append("PDK checkout has local modifications")
    if not pdk_config.is_file():
        errors.append(f"PDK has no LibreLane configuration for {pdk}: {pdk_config}")
    else:
        report["pdk"]["librelane_config_sha256"] = sha256_file(pdk_config)
    report["errors"] = errors
    return report
