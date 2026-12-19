"""Attempt workspaces: each try is a full copy of the project, so the original is never touched."""
from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
import shutil
import tomllib
from typing import Any

from chipflow.targets import project_target

# Sections that define what the chip must do. Changing them changes the question, not the answer.
SPEC_SECTIONS = ("technology", "clock", "reset", "io", "verification", "pads")
SPEC_PROJECT_KEYS = ("name", "top")
IGNORE = shutil.ignore_patterns("builds", "agent-runs", "__pycache__")


class WorkspaceError(ValueError):
    pass


def read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise WorkspaceError(f"{path}: {error}") from error


def spec_of(raw: dict[str, Any]) -> dict[str, Any]:
    spec = {k: raw.get(k) for k in SPEC_SECTIONS}
    spec["project"] = {k: raw.get("project", {}).get(k) for k in SPEC_PROJECT_KEYS}
    return spec


def spec_changes(original: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """Names of the specification fields that differ between two parsed chip.toml files."""
    a, b = spec_of(original), spec_of(candidate)
    changed = [k for k in SPEC_SECTIONS if a[k] != b[k]]
    changed += [f"project.{k}" for k in SPEC_PROJECT_KEYS if a["project"][k] != b["project"][k]]
    return changed


def testbench_files(raw: dict[str, Any]) -> set[str]:
    tests = (raw.get("verification") or {}).get("rtl_tests") or []
    return {str(t.get("testbench")) for t in tests if isinstance(t, dict)}


def file_hashes(project_dir: Path) -> dict[str, str]:
    out = {}
    for path in sorted(project_dir.rglob("*")):
        rel = path.relative_to(project_dir)
        if path.is_file() and not ({"builds", "agent-runs", "__pycache__"} & set(rel.parts)):
            out[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


class Workspace:
    """``root/<project>-<session>/attempt-NN``: copies of one original project."""

    def __init__(self, original: Path, root: Path, session: str):
        self.original = Path(original).resolve()
        if not (self.original / "chip.toml").is_file():
            raise WorkspaceError(f"{self.original} has no chip.toml")
        self.target = project_target(self.original / "chip.toml")
        self.session = session
        self.dir = Path(root).resolve() / f"{self.original.name}-{session}"
        self.original_raw = read_toml(self.original / "chip.toml")

    def attempts(self) -> list[Path]:
        return sorted(self.dir.glob("attempt-*")) if self.dir.is_dir() else []

    def new_attempt(self, base: Path | None = None) -> Path:
        """Copy the original (or an earlier attempt) to the next attempt directory."""
        number = len(self.attempts()) + 1
        path = self.dir / f"attempt-{number:02d}"
        shutil.copytree(base or self.original, path, ignore=IGNORE)
        return path

    def owns(self, path: Path) -> bool:
        try:
            Path(path).resolve().relative_to(self.dir)
            return True
        except ValueError:
            return False

    def check(self, attempt: Path, allow_spec_changes: bool = False) -> list[str]:
        """Problems that make an attempt unacceptable; empty when it keeps the specification."""
        problems = []
        candidate = read_toml(attempt / "chip.toml")
        changed = spec_changes(self.original_raw, candidate)
        if changed and not allow_spec_changes:
            problems.append("changes the specification: " + ", ".join(changed))
        if not allow_spec_changes:
            before, after = file_hashes(self.original), file_hashes(attempt)
            for tb in sorted(testbench_files(self.original_raw)):
                if before.get(tb) != after.get(tb):
                    problems.append(f"changes the testbench {tb}")
        return problems

    def diff(self, attempt: Path) -> str:
        """Unified diff of every text file that differs from the original."""
        before, after = file_hashes(self.original), file_hashes(attempt)
        lines: list[str] = []
        for rel in sorted(set(before) | set(after)):
            if before.get(rel) == after.get(rel):
                continue
            a = (self.original / rel).read_text(encoding="utf-8", errors="replace").splitlines(True) if rel in before else []
            b = (attempt / rel).read_text(encoding="utf-8", errors="replace").splitlines(True) if rel in after else []
            lines += difflib.unified_diff(a, b, f"a/{rel}", f"b/{rel}")
        return "".join(lines)


def implementation_of(raw: dict[str, Any]) -> dict[str, Any]:
    """What an agent may change: the floorplan and the flow tuning."""
    return {"floorplan": raw.get("floorplan") or {}, "librelane": raw.get("librelane") or {}}


def describe_project(project_dir: Path) -> dict[str, Any]:
    raw = read_toml(Path(project_dir) / "chip.toml")
    return {"name": raw.get("project", {}).get("name"), "top": raw.get("project", {}).get("top"),
            "target": raw.get("technology", {}).get("id"), "files": sorted(file_hashes(Path(project_dir))),
            "spec": json.loads(json.dumps(spec_of(raw), default=str))}
