"""Wire-capacitance sensitivity cases for routed timing."""
from collections import defaultdict
import math
from pathlib import Path
import re

from chipauto.stages.library_model import _matching_brace, _read_bounded, _strip_liberty_comments, parse_liberty
from . import estimate, spef

UPPER_FACTOR = 1.5
LIGHT_FACTOR = 1e-6
CASES = ("light", "heavy", "clock_heavy", "clock_light")


def bound_nets(nets_pf: dict[str, float], clock_nets: set[str]) -> dict[str, dict[str, float]]:
    """Bound each wire independently, retaining a positive scale for light wires."""
    cases = {name: {} for name in CASES}
    for net, value in nets_pf.items():
        light, heavy = LIGHT_FACTOR * value, UPPER_FACTOR * value
        if not 0 < light < heavy or not math.isfinite(heavy):
            raise ValueError(f"cannot bound {net} at {value} pF")
        cases["light"][net] = light
        cases["heavy"][net] = heavy
        cases["clock_heavy"][net] = heavy if net in clock_nets else light
        cases["clock_light"][net] = light if net in clock_nets else heavy
    return cases


def clock_nets(routed, liberty: Path, clock: str) -> set[str]:
    """Follow the routed DEF netlist through combinational loads, stopping at storage."""
    cells = parse_liberty(liberty).cells
    # The shared model recognizes sequential groups but does not expose clock attributes.
    body = _strip_liberty_comments(_read_bounded(liberty))
    stops = {name for name, cell in cells.items() if cell.sequential}
    for match in re.finditer(r'\bcell\s*\(\s*"?([^"\s)]+)"?\s*\)\s*\{', body):
        block = body[match.end():_matching_brace(body, match.end()) - 1]
        if re.search(r"\bclock_gating_integrated_cell\s*:|\bclock_gate_out_pin\s*:\s*true", block):
            stops.discard(match.group(1))
        elif re.search(r'\bclock\s*:\s*"?true"?\s*;', block):
            stops.add(match.group(1))
    masters = {c.name: c.master for c in routed.components}
    outputs = defaultdict(set)
    sinks = defaultdict(set)
    roots = set()
    for net in routed.nets:
        name = spef._plain(net.name)
        for instance, pin in net.connections:
            if instance == "PIN":
                if pin == clock:
                    roots.add(name)
                continue
            master = masters[instance]
            if master not in cells or pin not in cells[master].pins:
                raise ValueError(f"no Liberty direction for {master}/{pin}")
            cell = cells[master]
            direction = cell.pins[pin].direction
            if direction == "output":
                outputs[instance].add(name)
            elif direction == "input":
                if master not in stops:
                    sinks[name].add(instance)
            else:
                raise ValueError(f"unsupported direction for {master}/{pin}")
    if len(roots) != 1:
        raise ValueError(f"expected one routed clock port {clock}")
    pending = list(roots)
    while pending:
        for load in sinks[pending.pop()]:
            for net in outputs[load] - roots:
                roots.add(net)
                pending.append(net)
    return roots


def reference_nets(source: Path, estimates: dict[str, float], plausible: bool) -> dict[str, float]:
    data = spef.read_spef(source)
    scale = spef.capacitance_scale_pf(data)
    if data["problems"] or scale is None or not estimates:
        raise ValueError("missing routed estimates or invalid raw SPEF")
    result = {}
    for name, value in estimates.items():
        raw = data["nets"].get(name, 0) * scale
        if raw <= 0:
            raise ValueError(f"cannot scale {name}: missing or zero raw capacitance")
        result[name] = max(raw, value) if plausible else value
    return result


def _capacitive_nets(path):
    """A positive header total alone cannot put capacitance on an STA path."""
    names, populated = {}, set()
    net = None
    in_caps = False
    for line in path.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("//"):
            continue
        tag = fields[0]
        if tag.startswith("*"):
            in_caps = tag == "*CAP"
            if tag == "*D_NET":
                net = spef._plain(names.get(fields[1], fields[1]))
            elif re.fullmatch(r"\*\d+", tag):
                names[tag] = fields[1]
        elif in_caps and float(fields[-1]) > 0:
            populated.add(net)
    return populated


def write_case(source: Path, target: Path, wanted: dict[str, float]) -> None:
    """Check both the number of rewrites and each resulting net total."""
    changed = estimate.rescale_spef(source, target, wanted)
    data = spef.read_spef(target)
    scale = spef.capacitance_scale_pf(data)
    if data["problems"] or scale is None:
        raise ValueError(f"invalid scaled SPEF {target.name}")
    missing = wanted.keys() - _capacitive_nets(target)
    if missing:
        raise ValueError(f"no positive scaled capacitor for {min(missing)}")
    for name, value in wanted.items():
        if not math.isclose(data["nets"].get(name, 0) * scale, value, rel_tol=5e-6):
            raise ValueError(f"could not scale {name} to {value:g} pF")
    if changed != len(wanted):
        raise ValueError(f"scaled {changed} of {len(wanted)} routed nets")
