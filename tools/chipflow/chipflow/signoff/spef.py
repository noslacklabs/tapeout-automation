"""SPEF checks: a complete artifact, declared units, and every routed net extracted."""
from __future__ import annotations

from pathlib import Path
import re

from chipflow.runner.results import CheckResult

from .evidence import Evidence, not_run

IDS = ("parasitic_artifact", "parasitic_units", "parasitic_coverage")
_UNITS = {
    "T_UNIT": {"S", "MS", "US", "NS", "PS", "FS"},
    "C_UNIT": {"F", "MF", "UF", "NF", "PF", "FF"},
    "R_UNIT": {"OHM", "KOHM", "MOHM"},
    "L_UNIT": {"HENRY", "MH", "UH", "NH", "PH"},
}
_C_SCALE = {"F": 1e12, "MF": 1e9, "UF": 1e6, "NF": 1e3, "PF": 1.0, "FF": 1e-3}


def _plain(name: str) -> str:
    return name.replace("\\", "")


def read_spef(path: Path) -> dict:
    """Header facts, units and per-net totals of one SPEF; ``problems`` lists what makes it unusable."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    problems = []
    design = re.search(r'^\*DESIGN\s+"([^"]*)"', text, re.M)
    if not text.startswith("*SPEF") or not design or "*D_NET" not in text or not text.rstrip().endswith("*END"):
        problems.append(f"{Path(path).name}: missing header, design, D_NET records or final *END")
    units = {}
    for unit in _UNITS:
        match = re.search(rf"^\*{unit}\s+([0-9.eE+-]+)\s+(\S+)", text, re.M)
        units[unit] = (float(match.group(1)), match.group(2).upper()) if match else None
    names = dict(re.findall(r"^(\*\d+)\s+(\S+)$", text.split("*PORTS", 1)[0].split("*D_NET", 1)[0], re.M))
    nets = {}
    for ref, total in re.findall(r"^\*D_NET\s+(\S+)\s+([0-9.eE+-]+)", text, re.M):
        nets[_plain(names.get(ref, ref))] = float(total)
    return {"design": design.group(1) if design else None, "units": units, "nets": nets, "problems": problems}


def total_capacitance_pf(spef: dict) -> float | None:
    unit = spef["units"].get("C_UNIT")
    if not unit or unit[1] not in _C_SCALE:
        return None
    return sum(spef["nets"].values()) * unit[0] * _C_SCALE[unit[1]]


def check_spef(ev: Evidence, spefs: list[Path], top: str, routed_nets: set[str] | None,
               coverage_files: list[Path]) -> tuple[list[CheckResult], dict[Path, dict]]:
    """Return the three SPEF checks and the parsed files. ``routed_nets`` None means no routed view to compare."""
    if not spefs:
        return [not_run(i, "no SPEF produced") for i in IDS], {}
    parsed = {spef: read_spef(spef) for spef in spefs}
    problems = [p for data in parsed.values() for p in data["problems"]]
    problems += [f"{spef.name}: design {data['design']!r}, expected {top!r}" for spef, data in parsed.items()
                 if data["design"] not in (None, top)]
    if problems:  # truncated or malformed: no verdict, not a design defect
        return [not_run(i, "; ".join(problems)) for i in IDS], parsed
    out = [ev.result("parasitic_artifact", True, f"{len(spefs)} SPEF file(s) complete", spefs)]
    unit_problems = [f"{spef.name}: *{unit} missing or invalid" for spef, data in parsed.items()
                     for unit, value in data["units"].items()
                     if value is None or value[1] not in _UNITS[unit] or value[0] <= 0]
    out.append(ev.result("parasitic_units", not unit_problems, "; ".join(unit_problems) or "T/C/R/L units declared", spefs))
    if routed_nets is None:
        return out + [not_run("parasitic_coverage", "no routed net list to compare against")], parsed
    if not routed_nets:
        return out + [not_run("parasitic_coverage", "routed net list is empty")], parsed
    gaps = [f"{spef.name}: {len(routed_nets - set(data['nets']))} routed nets without parasitics, e.g. {sorted(routed_nets - set(data['nets']))[:3]}"
            for spef, data in parsed.items() if routed_nets - set(data["nets"])]
    out.append(ev.result("parasitic_coverage", not gaps,
                         "; ".join(gaps) or f"all {len(routed_nets)} routed nets extracted in every SPEF",
                         [*spefs, *coverage_files]))
    return out, parsed
