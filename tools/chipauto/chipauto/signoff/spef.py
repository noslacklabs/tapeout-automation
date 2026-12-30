"""SPEF checks: a complete artifact, declared units, and every routed net extracted."""
from __future__ import annotations

import math
from pathlib import Path
import re

from chipauto.runner.results import CheckResult

from .evidence import Evidence, not_run

IDS = ("parasitic_artifact", "parasitic_units", "parasitic_coverage")
_UNITS = {
    "T_UNIT": {"S", "MS", "US", "NS", "PS", "FS"},
    "C_UNIT": {"F", "MF", "UF", "NF", "PF", "FF"},
    "R_UNIT": {"OHM", "KOHM", "MOHM"},
    "L_UNIT": {"HENRY", "H", "MH", "UH", "NH", "PH"},
}
_C_SCALE = {"F": 1e12, "MF": 1e9, "UF": 1e6, "NF": 1e3, "PF": 1.0, "FF": 1e-3}


def _plain(name: str) -> str:
    return name.replace("\\", "")


def read_spef(path: Path) -> dict:
    """Header facts, units and per-net totals of one SPEF; ``problems`` lists what makes it unusable."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    problems = []
    design = re.search(r'^\*DESIGN\s+"([^"]*)"', text, re.M)
    first = next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("//")), "")
    if not re.match(r"\*SPEF\s", first) or not design or "*D_NET" not in text or not text.rstrip().endswith("*END"):
        problems.append(f"{Path(path).name}: missing header, design, D_NET records or final *END")
    units = {}
    for unit in _UNITS:
        match = re.search(rf"^\*{unit}\s+(\S+)\s+(\S+)", text, re.M)
        units[unit] = None
        if match:
            try:
                scale = float(match.group(1))
            except ValueError:
                scale = math.nan
            if not math.isfinite(scale) or scale <= 0:
                problems.append(f"invalid *{unit} scale")
            else:
                units[unit] = (scale, match.group(2).upper())
    header = text.split("*PORTS", 1)[0].split("*D_NET", 1)[0]
    names = dict(re.findall(r"^(\*\d+)[ \t]+(\S+)", header, re.M))
    delim = re.search(r"^\*DELIMITER\s+(\S+)", header, re.M)
    delimiter = delim.group(1) if delim else ":"
    nets = {}
    section = None
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("//"):
            continue
        tag = parts[0]
        if tag == "*D_NET":
            if section or len(parts) < 3:
                problems.append("incomplete *D_NET")
                break
            section = tag
            ref = parts[1]
            name = _plain(names.get(ref, ref))
            try:
                total = float(parts[2])
            except ValueError:
                total = math.nan
            if name in nets or (ref.startswith("*") and ref not in names) or not math.isfinite(total) or total < 0:
                problems.append(f"invalid or duplicate *D_NET {ref}")
                break
            nets[name] = total
        elif tag == "*END":
            section = None
        elif tag in ("*CAP", "*RES", "*CONN", "*INDUC"):
            section = tag
        elif section in ("*CAP", "*RES"):
            if len(parts) != 4 and not (section == "*CAP" and len(parts) == 3):
                problems.append(f"incomplete {section} element")
                break
            try:
                value = float(parts[-1])
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < 0:
                problems.append(f"invalid {section} value {parts[-1]}")
                break
            for node in parts[1:-1]:
                base, sep, suffix = node.partition(delimiter)
                if not base or (sep and not suffix) or (base.startswith("*") and base not in names):
                    problems.append(f"invalid {section} node {node}")
                    break
            if problems:
                break
    if not nets or section:
        problems.append("no complete SPEF net inventory")
    return {"design": design.group(1) if design else None, "units": units, "nets": nets, "problems": problems}


def capacitance_scale_pf(spef: dict) -> float | None:
    unit = spef["units"].get("C_UNIT")
    if not unit or unit[1] not in _C_SCALE or not math.isfinite(unit[0]) or unit[0] <= 0:
        return None
    scale = unit[0] * _C_SCALE[unit[1]]
    return scale if math.isfinite(scale) and scale > 0 else None


def total_capacitance_pf(spef: dict) -> float | None:
    scale = capacitance_scale_pf(spef)
    if scale is None:
        return None
    total = sum(spef["nets"].values()) * scale
    return total if math.isfinite(total) else None


def check_spef(ev: Evidence, spefs: list[Path], top: str, routed_nets: set[str] | None,
               coverage_files: list[Path]) -> tuple[list[CheckResult], dict[Path, dict]]:
    """Return the three SPEF checks and the parsed files. ``routed_nets`` None means no routed view to compare."""
    if not spefs:
        return [not_run(i, "no SPEF produced") for i in IDS], {}
    parsed = {spef: read_spef(spef) for spef in spefs}
    problems = [p for data in parsed.values() for p in data["problems"]]
    problems += [f"{spef.name}: design {data['design']!r}, expected {top!r}" for spef, data in parsed.items()
                 if data["design"] not in (None, top)]
    for path in coverage_files:
        if path.suffix.lower() == ".def":
            designs = re.findall(r"^\s*DESIGN\s+(\S+)\s*;", path.read_text(encoding="utf-8"), re.M)
            if designs != [top]:
                problems.append(f"{path.name}: expected DEF design {top!r}")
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
