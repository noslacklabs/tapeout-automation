"""Wire capacitance from routed length: a sanity reference for an extraction, not an extraction.

The tech LEF gives each routing layer an area and an edge capacitance. Length times those figures ignores
crossings and coupling, but it is the right order of magnitude, so a SPEF total many times away from it means
a unit or rule-file error. ``rescale_spef`` keeps a SPEF's RC network and sets each net's total to the estimate.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re

from chipauto.signoff.spef import _C_SCALE, _plain, read_spef

# An extraction whose total is outside this range of the estimate is not credible.
PLAUSIBLE_RATIO = (1 / 3, 3.0)


def lef_wire_capacitance(tech_lef: Path) -> dict[str, tuple[float, float]]:
    """{routing layer: (pF per um2, pF per um of edge)} for the layers whose LEF entry states both."""
    text = re.sub(r"#[^\n]*", "", Path(tech_lef).read_text(encoding="utf-8", errors="replace"))
    unit = re.search(r"\bCAPACITANCE\s+PICOFARADS\s+([0-9.eE+-]+)\s*;", text)
    if unit and float(unit.group(1)) <= 0:
        raise ValueError(f"{Path(tech_lef).name} has invalid CAPACITANCE PICOFARADS unit: {unit.group(1)}")
    scale = 1.0 / float(unit.group(1)) if unit else 1.0
    found = {}
    for name, body in re.findall(r"^\s*LAYER\s+(\S+)\s*$(.*?)^\s*END\s+\1\s*$", text, re.M | re.S):
        area = re.search(r"\bCAPACITANCE\s+CPERSQDIST\s+([0-9.eE+-]+)", body)
        edge = re.search(r"\bEDGECAPACITANCE\s+([0-9.eE+-]+)", body)
        if re.search(r"\bTYPE\s+ROUTING\b", body) and area and edge:
            found[name] = (float(area.group(1)) * scale, float(edge.group(1)) * scale)
    return found


def estimate_nets_pf(wires, caps: dict[str, tuple[float, float]], dbu_per_um: int = 1000) -> dict[str, float]:
    """Per-net pF of routed boxes (half-width end extensions removed). A layer without figures is an error."""
    totals: dict[str, float] = defaultdict(float)
    for wire in wires:
        x0, y0, x1, y1 = wire.box
        short, long_ = sorted((x1 - x0, y1 - y0))
        if wire.layer not in caps:
            raise ValueError(f"tech LEF gives no wire capacitance for {wire.layer}")
        area, edge = caps[wire.layer]
        totals[_plain(wire.net)] += max(long_ - short, 0) / dbu_per_um * (short / dbu_per_um * area + 2 * edge)
    return dict(totals)


def plausible(total_pf: float | None, estimate_pf: float) -> bool:
    return total_pf is not None and estimate_pf > 0 and PLAUSIBLE_RATIO[0] <= total_pf / estimate_pf <= PLAUSIBLE_RATIO[1]


def rescale_spef(source: Path, target: Path, nets_pf: dict[str, float]) -> int:
    """Copy a SPEF with every estimated net's capacitances scaled to its estimate; returns the nets changed."""
    data = read_spef(source)
    if data["problems"] or not data["units"].get("C_UNIT"):
        raise ValueError(f"{Path(source).name} is not a usable SPEF")
    value, name = data["units"]["C_UNIT"]
    if name not in _C_SCALE or value <= 0:
        raise ValueError(f"{Path(source).name} has invalid C_UNIT")
    to_unit = 1.0 / (value * _C_SCALE[name])
    text = Path(source).read_text(encoding="utf-8", errors="replace")
    names = dict(re.findall(r"^(\*\d+)[ \t]+(\S+)", text.split("*PORTS", 1)[0].split("*D_NET", 1)[0], re.M))
    out, factor, in_cap, changed = [], 1.0, False, 0
    for line in text.splitlines():
        head = re.match(r"^\*D_NET\s+(\S+)\s+([0-9.eE+-]+)", line)
        if head:
            old = float(head.group(2))
            wanted = nets_pf.get(_plain(names.get(head.group(1), head.group(1))))
            factor, in_cap = 1.0, False
            if wanted is not None and wanted > 0 and old > 0:
                factor, changed = wanted * to_unit / old, changed + 1
            line = f"*D_NET {head.group(1)} {old * factor:.6g}"
        elif line.startswith("*"):
            in_cap = line.split()[0] == "*CAP"
        elif in_cap and line.strip() and not line.lstrip().startswith("//"):
            fields = line.split()
            fields[-1] = f"{float(fields[-1]) * factor:.6g}"
            line = " ".join(fields)
        out.append(line)
    Path(target).write_text("\n".join(out) + "\n", encoding="utf-8")
    return changed
