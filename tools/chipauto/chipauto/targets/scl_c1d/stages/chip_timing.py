"""Board-level STA with Liberty pads around the routed core."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from itertools import zip_longest
import json
import math
from pathlib import Path
import re
import sys
from typing import Mapping

from chipauto.runner.execution import Assessment, StageSpec, sha256_file
from chipauto.runner.results import CHIP_TIMING_IDS, CheckResult, CheckStatus
from chipauto.signoff import estimate, sta, wire_bounds
from chipauto.signoff.evidence import Evidence
from chipauto.stages.evidence import check_logs, unusable, verified_tool
from chipauto.stages.library_model import LibertyCell, parse_liberty
from chipauto.stages.staging import copy_verified_dependency

from .def_model import read_def
from .signoff import CORNERS, ESTIMATED_SPEF, PARASITICS, SPEF, _envelope


def _identifier(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
        raise ValueError(f"unsupported identifier {name!r}")
    return name


def _pins(cell: LibertyCell) -> tuple[str, str]:
    pins = [pin for pin in cell.pins.values() if not pin.is_power]
    by_direction = {pin.direction: _identifier(pin.name) for pin in pins}
    if len(pins) != 2 or set(by_direction) != {"input", "output"}:
        raise ValueError(f"{cell.name} must have one input and one output")
    return by_direction["input"], by_direction["output"]


def _pads(floorplan):
    pads = [p for p in floorplan["pads"] if p.get("kind", "signal") == "signal" and p.get("unused") is None]
    if not pads or any(type(p["pad"]) is not int or p["pad"] < 1 or p["dir"] not in ("in", "out") for p in pads):
        raise ValueError("invalid signal pad inventory")
    for field in ("pad", "port", "core_port"):
        if len({p[field] for p in pads}) != len(pads):
            raise ValueError(f"duplicate pad {field}")
    return pads


def chip_netlist(floorplan: dict, pad_cells: Mapping[str, LibertyCell], core_top: str) -> str:
    pads = _pads(floorplan)
    ports = [f"PAD{p['pad']}" for p in pads]
    lines = [f"module chip({', '.join(ports)});"]
    instances = []
    buses = {}
    for p, port in zip(pads, ports):
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_$]*)(?:\[(0|[1-9]\d*)\])?", p["core_port"])
        if not match:
            raise ValueError(f"unsupported core bit {p['core_port']}")
        base, bit = match.groups()
        buses.setdefault(base, set()).add(int(bit) if bit is not None else None)
        cell = _identifier(p["cell"])
        if cell not in pad_cells:
            raise ValueError(f"no pad Liberty for {cell}")
        a, z = _pins(pad_cells[cell])
        wire = "core_" + p["core_port"]
        source, sink = (port, wire) if p["dir"] == "in" else (wire, port)
        lines.append(f"  {p['dir']}put {port};")
        instances.append(f"  {cell} xpad{p['pad']} (.{a}({source}), .{z}({sink}));")
    for base, bits in buses.items():
        if bits != {None} and bits != set(range(len(bits))):
            raise ValueError(f"incomplete bus {base}")
        width = "" if bits == {None} else f"[{len(bits)-1}:0] "
        lines.append(f"  wire {width}core_{base};")
    args = ", ".join(f".{base}(core_{base})" for base in buses)
    return "\n".join([*lines, *instances, f"  {_identifier(core_top)} u_core ({args});", "endmodule", ""])


def pad_outline_lef(pad_cells: Mapping[str, LibertyCell]) -> str:
    """Link-only outlines. All electrical data comes from Liberty."""
    lines = ["VERSION 5.8 ;"]
    for name, cell in sorted(pad_cells.items()):
        lines.extend([f"MACRO {_identifier(name)}", " CLASS PAD ;", " SIZE 1 BY 1 ;"])
        for pin, direction in zip(_pins(cell), ("INPUT", "OUTPUT")):
            lines.extend([f" PIN {pin}", f"  DIRECTION {direction} ;", f" END {pin}"])
        lines.append(f"END {name}")
    return "\n".join([*lines, "END LIBRARY", ""])


def _constraints(project, pads):
    by_name = {p["port"]: p for p in pads}
    delays = {}
    for direction, entries in (("in", project.io.inputs), ("out", project.io.outputs)):
        for delay in entries:
            name = delay.port
            if name not in by_name:
                name = name.removesuffix("[0]") if name.endswith("[0]") else name + "[0]"
            if name in delays or name == project.clock.port or by_name.get(name, {}).get("dir") != direction:
                raise ValueError(f"invalid board timing for {delay.port}")
            delays[name] = delay
    if set(delays) | {project.clock.port} != set(by_name) or by_name[project.clock.port]["dir"] != "in":
        raise ValueError("board delays and clock do not cover signal pads")
    return delays


def chip_sdc(project, floorplan) -> str:
    pads = _pads(floorplan)
    delays = _constraints(project, pads)
    clock = project.clock
    name = _identifier(clock.port)
    ports = {p["port"]: f"[get_ports {{PAD{p['pad']}}}]" for p in pads}
    rise, fall = clock.waveform_ns
    lines = [f"create_clock -name {{{name}}} -period {clock.period_ns} -waveform {{{rise} {fall}}} {ports[name]}",
             f"set_clock_uncertainty {clock.uncertainty_ns} [get_clocks {{{name}}}]",
             "set_propagated_clock [all_clocks]"]
    for p in pads:
        port = ports[p["port"]]
        if p["dir"] == "in":
            lines.append(f"set_input_transition {clock.transition_ns} {port}")
        if p["port"] == name:
            continue
        delay = delays[p["port"]]
        command = f"set_{p['dir']}put_delay -clock {{{name}}}"
        lines.extend([f"{command} -min {delay.min_ns} {port}", f"{command} -max {delay.max_ns} {port}"])
        if p["dir"] == "out":
            if delay.load_pf is None:
                raise ValueError(f"missing board load for {delay.port}")
            lines.append(f"set_load {delay.load_pf} {port}")
            if delay.receiver_max_transition_ns is not None:  # only tightens the library limit in the tool
                lines.append(f"set_max_transition {delay.receiver_max_transition_ns} {port}")
    return "\n".join(lines) + "\n"


def chip_sta_script(top, netlist, sdc, corner, lefs=()) -> str:
    if not corner.spef:
        raise ValueError("chip timing requires core parasitics")
    netlist = Path(netlist)
    routed = netlist.with_name("routed.v")
    wrapper = netlist.with_name("chip.v") if netlist == routed else netlist
    lines = [f"read_lef {sta._tcl(path)}" for path in lefs]
    lines.extend(f"read_liberty {sta._tcl(path)}" for path in corner.liberty)
    lines.extend([f"read_verilog {sta._tcl(routed)}", f"read_verilog {sta._tcl(wrapper)}", "link_design -hier chip",
                  f"read_sdc {sta._tcl(sdc)}", f"read_spef {sta._tcl(corner.spef)}"])
    return "\n".join(lines) + r"""
set out [open summary.txt w]
puts $out "clocks [llength [all_clocks]]"
foreach c [all_clocks] { puts $out "clock [get_name $c] [get_property $c period]" }
foreach p [get_ports *] { puts $out "port [get_full_name $p] [get_property $p direction]" }
set cells [get_cells -hierarchical *]
puts $out "cells [llength $cells]"
set pads [open pads.rpt w]
set timed 0
foreach c $cells {
    set name [get_full_name $c]
    if {[string match xpad* $name]} { puts $pads "$name [get_property $c ref_name]" }
    if {[llength [get_pins -of_objects $c -filter "direction==input"]] &&
        [llength [get_pins -of_objects $c -filter "direction==output"]]} { incr timed }
}
puts $pads done
close $pads
puts $out "timed_cells $timed"
foreach p [get_pins -hierarchical *] {
    set nets [get_nets -quiet -of_objects $p]
    if {$nets eq "NULL"} { set nets {} }
    if {![llength $nets] || ([llength $nets] == 1 && [llength [get_pins -of_objects $nets]] == 1 &&
        ![llength [get_ports -of_objects $nets]])} {
        if {[get_property $p direction] eq "output"} {
            puts $out "unloaded [get_full_name $p]"
        } else {
            puts $out "undriven [get_full_name $p]"
        }
    }
}
puts $out "endpoints [llength [sta::endpoints]]"
puts $out "setup_ws_s [sta::worst_slack_cmd max]"
puts $out "hold_ws_s [sta::worst_slack_cmd min]"
puts $out "setup_vio [sta::endpoint_violation_count max]"
puts $out "hold_vio [sta::endpoint_violation_count min]"
report_check_types -max_slew -max_capacitance -max_fanout -violators > limits.rpt
puts $out "slew_vio [sta::max_slew_violation_count]"
puts $out "cap_vio [sta::max_capacitance_violation_count]"
puts $out "fanout_vio [sta::max_fanout_violation_count]"
check_setup -verbose -unconstrained_endpoints -multiple_clock -no_clock -no_input_delay -loops -generated_clocks > check_setup.rpt
report_parasitic_annotation -report_unannotated > annotation.rpt
report_checks -path_delay max -group_path_count 5 -digits 4 > max.rpt
report_checks -path_delay min -group_path_count 5 -digits 4 > min.rpt
puts $out "report_files [llength [glob -nocomplain check_setup.rpt annotation.rpt limits.rpt min.rpt max.rpt]]"
puts $out "done 1"
close $out
"""


def _rc_values(text):
    section = None
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("//"):
            continue
        if fields[0].startswith("*"):
            section = fields[0]
            if section == "*D_NET":
                yield section, fields[2]
        elif section in ("*CAP", "*RES"):
            yield section, fields[-1]


def chip_spef(core_spef: str, floorplan, pad_cells, core_top) -> str:
    """Lift OpenRCX nodes into the linked hierarchy, including the pad ends of port wires."""
    boundary = {}
    for p in _pads(floorplan):
        a, z = _pins(pad_cells[p["cell"]])
        boundary[p["core_port"]] = (f"xpad{p['pad']}", z if p["dir"] == "in" else a,
                                    "O" if p["dir"] == "in" else "I")
    names = {}
    delim = ":"
    section = None
    design = False
    net = None
    nets = set()
    ports = set()
    out = []

    def resolve(ref):
        if ref.startswith("*") and ref not in names:
            raise ValueError(f"unknown SPEF reference {ref}")
        return names.get(ref, ref)

    def node(ref):
        base, sep, suffix = ref.partition(delim)
        name = resolve(base)
        plain = name.replace("\\", "")
        if plain in boundary:
            if not sep:
                inst, pin, _ = boundary[plain]
                return inst + delim + pin
            if suffix.isdigit():
                return "core_" + plain + sep + suffix
        return "u_core/" + name + sep + suffix

    for line in core_spef.splitlines():
        f = line.split()
        if not f or f[0].startswith("//"):
            out.append(line)
            continue
        tag = f[0]
        if tag == "*DESIGN":
            if design or f[1:] != [f'"{core_top}"']:
                raise ValueError("SPEF design differs from core")
            design = True
            f[1] = '"chip"'
        elif tag == "*DIVIDER" and f[1:] != ["/"]:
            raise ValueError("unsupported SPEF hierarchy divider")
        elif tag == "*DELIMITER":
            delim = f[1]
        elif tag in ("*NAME_MAP", "*PORTS"):
            section = tag
            continue
        elif tag == "*D_NET":
            if net is not None or len(f) != 3:
                raise ValueError("incomplete SPEF network")
            section = tag
            name = resolve(f[1])
            net = name.replace("\\", "")
            if net in nets:
                raise ValueError(f"duplicate SPEF net {net}")
            nets.add(net)
            f[1] = "core_" + net if net in boundary else "u_core/" + name
        elif section == "*NAME_MAP":
            if not re.fullmatch(r"\*\d+", tag) or len(f) != 2 or tag in names:
                raise ValueError("invalid SPEF name map")
            names[tag] = f[1]
            continue
        elif section == "*PORTS":
            continue
        elif tag == "*END":
            if net is None:
                raise ValueError("unmatched SPEF end")
            section = net = None
        elif tag in ("*CONN", "*CAP", "*RES"):
            section = tag
        elif section == "*CONN" and tag == "*P":
            port = resolve(f[1]).replace("\\", "")
            if port != net or port not in boundary or port in ports:
                raise ValueError(f"unexpected SPEF port {port}")
            ports.add(port)
            direction = boundary[port][2]
            if f[2] != ("I" if direction == "O" else "O"):
                raise ValueError(f"wrong SPEF direction for {port}")
            f[:3] = ["*I", node(f[1]), direction]
        elif section == "*CONN" and tag == "*I":
            f[1] = node(f[1])
        elif section in ("*CAP", "*RES"):
            if len(f) != 4 and not (section == "*CAP" and len(f) == 3):
                raise ValueError(f"invalid {section} element")
            f[1:-1] = [node(ref) for ref in f[1:-1]]
        else:
            out.append(line)
            continue
        out.append(" ".join(f))
    if not design or not nets or net is not None or ports != nets.intersection(boundary):
        raise ValueError("incomplete SPEF or missing boundary connection")
    result = "\n".join(out) + "\n"
    if any(a != b for a, b in zip_longest(_rc_values(result), _rc_values(core_spef))):
        raise ValueError("chip SPEF changed the RC inventory or values")
    return result


@dataclass(frozen=True)
class _Limit:
    corner: str
    kind: str
    pin: str
    limit: float
    value: float

    def describe(self, loads):
        load = loads.get(self.pin)
        board = "" if load is None else f", board load {load:g} pF"
        return f"{self.corner} max {self.kind} {self.pin} value {self.value:g}, limit {self.limit:g}{board}"


def _violations(body, summary, corner):
    counters = {"slew": "slew_vio", "capacitance": "cap_vio", "fanout": "fanout_vio"}
    rows = []
    kind = None
    sections = set()
    for line in body.splitlines():
        title = line.strip().lower()
        if not title or (kind and set(title) == {"-"}):
            continue
        if title.startswith("max ") and title[4:] in counters:
            kind = title[4:]
            if kind in sections:
                raise ValueError(f"{corner} repeated {title} section")
            sections.add(kind)
            continue
        if kind and title.startswith("pin ") and "limit" in title and "slack" in title:
            continue
        fields = line.split()
        if not kind or len(fields) not in (4, 5) or fields[-1] != "(VIOLATED)":
            raise ValueError(f"{corner} incomplete limit row: {line}")
        numbers = list(map(float, fields[1:-1]))
        limit, value = numbers[:2]
        if (not all(map(math.isfinite, numbers)) or value < limit or limit < 0
                or len(numbers) == 3 and numbers[2] > 0):
            raise ValueError(f"{corner} contradictory limit row: {line}")
        rows.append(_Limit(corner, kind, fields[0], limit, value))
    count = Counter(r.kind for r in rows)
    if sections != set(count):
        raise ValueError(f"{corner} truncated limit section")
    if sta._limit_conflict(body, summary) or any(count[k] != summary[key] for k, key in counters.items()):
        raise ValueError(f"{corner} limits.rpt disagrees with counters")
    return rows


def _worst(rows, loads):
    messages = []
    for kind in ("slew", "capacitance", "fanout"):
        group = [r for r in rows if r.kind == kind]
        if group:
            messages.append(max(group, key=lambda r: r.value - r.limit).describe(loads))
    return " / ".join(messages) or "no violations"


_REPORTS = ("sta.tcl", "summary.txt", "pads.rpt", "limits.rpt", "annotation.rpt", "check_setup.rpt",
            "max.rpt", "min.rpt", "sta.stdout.log", "sta.stderr.log")


def report_hashes(folder):
    return {name: sha256_file(folder / name) for name in _REPORTS if (folder / name).is_file()}


def _corner(folder, key, project, pads, allowed):
    s = sta.read_summary(folder)
    if not set(sta.SUMMARY_KEYS) <= s.keys() or s.get("report_files") != 5:
        raise ValueError(f"{key} incomplete summary")
    check_logs(*(folder / name for name in _REPORTS))
    issues = []
    inventory = (folder / "pads.rpt").read_text(encoding="utf-8").splitlines()
    if not inventory or inventory[-1] != "done" or any(len(row.split()) != 2 for row in inventory[:-1]):
        raise ValueError(f"{key} incomplete pad inventory")
    if sorted(inventory[:-1]) != sorted(f"xpad{p['pad']} {p['cell']}" for p in pads):
        issues.append("pad inventory differs from floorplan")
    if s["port"] != {f"PAD{p['pad']}": p["dir"] + "put" for p in pads}:
        issues.append("board ports differ from floorplan")
    if not sta._same_clock(s["clock"], project.clock.port, project.clock.period_ns):
        issues.append(f"wrong clock {s['clock']}")
    if not s["endpoints"] or s["timed_cells"] < len(pads):
        issues.append("missing endpoints or timed cells")
    if s["undriven"]:
        issues.append(f"undriven pins {sorted(s['undriven'])[:5]}")
    setup = (folder / "check_setup.rpt").read_text(encoding="utf-8").strip()
    if setup:
        issues.append("check_setup " + setup.splitlines()[0])
    annotation = (folder / "annotation.rpt").read_text(encoding="utf-8")
    # An unused core output, such as a flip-flop's inverted output, has no wire to annotate.
    unloaded = {pin for pin in s["unloaded"] if pin.startswith("u_core/")}
    missing = sta.unannotated_drivers(annotation, allowed | unloaded)
    if missing is None:
        raise ValueError(f"{key} incomplete annotation report")
    if missing:
        issues.append(f"unannotated {missing[:5]}")
    paths = {}
    for kind, delay in (("setup", "max"), ("hold", "min")):
        slack = s[kind + "_ws_s"] * 1e9
        failed = slack < 0 or s[kind + "_vio"] > 0
        path = folder / f"{delay}.rpt"
        if abs(slack) >= 1e29 or not sta._path_complete(path, failed):
            raise ValueError(f"{key} incomplete or inconsistent {path.name}")
        body = path.read_text(encoding="utf-8")
        endpoint = re.search(r"(?m)^\s*Endpoint:\s+(\S+)", body)[1]
        before_arrival = body.split("data arrival time", 1)[0]
        pins = re.findall(rf"(?m)\s({re.escape(endpoint)}/[^\s()]+)\s+\(", before_arrival)
        if pins:
            endpoint = pins[-1]
        paths[kind] = (failed, f"{key} {kind} slack {slack:.6g} ns at {endpoint}, {s[kind + '_vio']:g} violations")
    limits = _violations((folder / "limits.rpt").read_text(encoding="utf-8"), s, key)
    return [f"{key} {issue}" for issue in issues], paths, limits


def with_parasitic_artifacts(stage: StageSpec) -> StageSpec:
    """Expose the core stage's verified parasitic evidence for diagnostic consumers."""
    def assess(stage_dir, result, artifacts):
        result = stage.assess(stage_dir, result, artifacts)
        files = [a for c in result.checks if c.id == "parasitic_validation" for a in c.evidence]
        return replace(result, extra_artifacts=tuple(dict.fromkeys((*result.extra_artifacts, *files))))

    return replace(stage, assess=assess)


def _libraries(stage_dir, pads):
    cells = {}
    for _, (_, library) in CORNERS:
        all_cells = parse_liberty(stage_dir / library).cells
        for p in pads:
            name = p["cell"]
            if name not in all_cells or (name in cells and _pins(cells[name]) != _pins(all_cells[name])):
                raise ValueError(f"missing or inconsistent Liberty pad {name} in {library}")
            cells[name] = all_cells[name]
    return cells


def _judge(stage_dir, project, profile, pads, cells, evidence, label, bound_error):
    slots = {s.slot for s in profile.signal_slots}
    unused = sorted(slots - {p["pad"] for p in pads})
    delays = _constraints(project, pads)
    loads = {f"xpad{p['pad']}/{_pins(cells[p['cell']])[1]}": delays[p["port"]].load_pf
             for p in pads if p["dir"] == "out"}
    receivers = {f"xpad{p['pad']}/{_pins(cells[p['cell']])[1]}": delays[p["port"]].receiver_max_transition_ns
                 for p in pads if p["dir"] == "out"}
    ports = {pin.split("/")[0].removeprefix("x").upper(): pin for pin in loads}  # a board port is its pad's board pin
    allowed = {f"PAD{p['pad']}" for p in pads if p["dir"] == "in"} | loads.keys()
    checks = []
    artifacts = []

    def record(name, failed, message, reports):
        checks.append(CheckResult(name, CheckStatus.FAIL if failed else CheckStatus.PASS,
                                  f"{label}. {message}", reports, evidence.inputs))

    def reports(keys):
        files = tuple(evidence.art(stage_dir / key / name) for key in keys for name in _REPORTS)
        artifacts.extend(files)
        return files

    base = [kind for kind, _ in CORNERS]
    coverage, rows = [], []
    paths = {"setup": [], "hold": []}
    for key in base:
        issues, timings, limits = _corner(stage_dir / key, key, project, pads, allowed)
        coverage.extend(issues)
        for kind in paths:
            paths[kind].append(timings[kind])
        rows.extend(replace(r, pin=ports.get(r.pin, r.pin)) for r in limits)
    files = reports(base)
    detail = " / ".join(coverage) or f"{len(pads)} used pads covered"
    record("chip_timing_coverage", coverage,
           f"{detail}. unused slots {', '.join(map(str, unused)) or 'none'}. "
           f"Allowed unannotated board drivers {', '.join(sorted(allowed))}", files)
    for kind, values in paths.items():
        record("chip_timing_" + kind, any(failed for failed, _ in values), " / ".join(m for _, m in values), files)
    board = [r for r in rows if r.kind == "slew" and r.pin in loads]
    other = [r for r in rows if r.kind != "slew" or r.pin not in loads]
    record("chip_timing_limits", other, _worst(other, loads), files)
    # The board's receiver, where the project names its limit, decides. The library limit is still reported.
    slow = [r for r in board if receivers[r.pin] is None or r.value >= receivers[r.pin]]
    message = _worst(slow or board, loads)
    if any(limit is not None for limit in receivers.values()):
        message += ". Receiver limits " + ", ".join(f"{pin} {'library' if v is None else f'{v:g} ns'}" for pin, v in receivers.items())
        if board and not slow:
            message += f". Slower than the library limit but within the receiver limit: {len({r.pin for r in board})} pads"
    record("chip_pad_slew", slow, message, files)
    keys = [f"{case}/{kind}" for case in wire_bounds.CASES for kind in base]
    failures = []
    try:
        if bound_error:
            raise ValueError(bound_error)
        for key in keys:
            issues, timings, limits = _corner(stage_dir / key, key, project, pads, allowed)
            if issues:
                raise ValueError(" / ".join(issues))
            failures.extend(m for failed, m in timings.values() if failed)
            internal = [r for r in limits if r.kind != "fanout" and ports.get(r.pin, r.pin) not in loads]
            if internal:
                failures.append(_worst(internal, loads) + " / " + " / ".join(m for _, m in timings.values()))
        record("chip_timing_wire_bounds", failures, " / ".join(failures) or
               f"setup, hold and internal slew/capacitance met across {len(keys)} wire-bound runs", reports(keys))
    except (OSError, ValueError) as error:
        checks.append(sta.not_run("chip_timing_wire_bounds", f"{label}. {error}"))
        return Assessment(tuple(checks), "infrastructure", tuple(artifacts))
    failed = any(c.status == CheckStatus.FAIL for c in checks)
    return Assessment(tuple(checks), "design" if failed else None, tuple(artifacts))


def chip_sta_stage(project, profile, toolchain, run_dir) -> StageSpec:
    run_path = Path(run_dir).resolve()
    tool = toolchain.tool("openroad")
    timeout = max(project.resources.timeout_seconds, 600.0)
    run_count = len(CORNERS) * (1 + len(wire_bounds.CASES))
    prepared = {}
    label = "chip STA"
    bound_error = None

    def prepare(stage_dir):
        nonlocal label, bound_error
        prepared.clear()
        bound_error = None
        tool_row = verified_tool(tool)
        inputs = []

        def copy(producer, *names):
            for name in names:
                inputs.append(copy_verified_dependency(run_path, stage_dir, producer, name, name,
                                                       diagnostic=producer == "sta"))

        def generate(name, text):
            path = stage_dir / name
            path.write_text(text, encoding="utf-8")
            inputs.append({"id": name, "path": name, "sha256": sha256_file(path), "bytes": path.stat().st_size})

        copy("technology", "tech.lef", "cells.lef", *(lib for _, libs in CORNERS for lib in libs))
        copy("pnr", "floorplan.json", "routed.v", "routed.def")
        copy("sta", PARASITICS)
        selection = json.loads((stage_dir / PARASITICS).read_text(encoding="utf-8"))
        plausible = selection["plausible"]
        source = SPEF if plausible else ESTIMATED_SPEF
        if type(plausible) is not bool or selection["spef"] != source:
            raise ValueError("inconsistent STA parasitic selection")
        copy("sta", *dict.fromkeys((source, SPEF)))
        if plausible:
            description = "raw OpenRCX, validated" if profile.parasitics.validated else "raw OpenRCX, unvalidated, diagnostic"
        else:
            description = "routed-length estimate, diagnostic"
        label = f"{source} ({description})"
        floorplan = json.loads((stage_dir / "floorplan.json").read_text(encoding="utf-8"))
        pads = _pads(floorplan)
        if {p["pad"] for p in pads} - {s.slot for s in profile.signal_slots}:
            raise ValueError("floorplan uses an unknown signal slot")
        cells = _libraries(stage_dir, pads)
        top = project.top + "_core"
        generate("chip.v", chip_netlist(floorplan, cells, top))
        generate("pads.lef", pad_outline_lef(cells))
        generate("chip.sdc", chip_sdc(project, floorplan))

        def lift(path):
            return chip_spef(path.read_text(encoding="utf-8"), floorplan, cells, top)

        generate("chip.spef", lift(stage_dir / source))
        bounds = {}
        try:
            routed = read_def(stage_dir / "routed.def")
            if routed.design != top:
                raise ValueError("unexpected routed design")
            estimates = estimate.estimate_nets_pf(routed.wires, estimate.lef_wire_capacitance(stage_dir / "tech.lef"))
            reference = wire_bounds.reference_nets(stage_dir / SPEF, estimates, plausible)
            trees = [wire_bounds.clock_nets(routed, stage_dir / libs[0], project.clock.port) for _, libs in CORNERS]
            if any(tree != trees[0] for tree in trees):
                raise ValueError("clock connectivity differs across Liberty corners")
            for case, wanted in wire_bounds.bound_nets(reference, trees[0]).items():
                path = stage_dir / f"core-{case}.spef"
                wire_bounds.write_case(stage_dir / SPEF, path, wanted)
                generate(case + ".spef", lift(path))
                bounds[case] = str(stage_dir / (case + ".spef"))
        except (ValueError, OSError, KeyError, IndexError) as error:
            bound_error = f"wire bounds unavailable: {error}"
            bounds.clear()
        plan = {
            "chip_sta": True, "executable": str(tool.executable), "top": "chip",
            "netlist": str(stage_dir / "chip.v"), "sdc": str(stage_dir / "chip.sdc"),
            "lefs": [str(stage_dir / name) for name in ("tech.lef", "cells.lef", "pads.lef")],
            "corners": [{"name": kind, "kind": kind, "liberty": [str(stage_dir / lib) for lib in libs],
                         "spef": str(stage_dir / "chip.spef")} for kind, libs in CORNERS],
            "timeout_s": timeout, "threads": project.resources.threads, "bounds": bounds,
        }
        generate("plan.json", json.dumps(plan, indent=2))
        prepared.update({row["path"]: row["sha256"] for row in inputs})
        return _envelope("chip_sta", project, run_path, inputs, (tool_row,), ("sta-runs.json",))

    def assess(stage_dir, result, artifacts):
        try:
            if not prepared or not result.succeeded:
                raise ValueError("incomplete chip STA execution")
            for name, digest in prepared.items():
                if sha256_file(stage_dir / name) != digest:
                    raise ValueError(f"{name} changed after preparation")
            keys = [kind for kind, _ in CORNERS]
            if not bound_error:
                keys.extend(f"{case}/{kind}" for case in wire_bounds.CASES for kind, _ in CORNERS)
            runs = json.loads((stage_dir / "sta-runs.json").read_text(encoding="utf-8"))
            if runs != [dict(corner=k, returncode=0, timed_out=False, reports=report_hashes(stage_dir / k))
                        for k in keys]:
                raise ValueError("inconsistent chip STA run inventory")
            pads = _pads(json.loads((stage_dir / "floorplan.json").read_text(encoding="utf-8")))
            return _judge(stage_dir, project, profile, pads, _libraries(stage_dir, pads),
                          Evidence(run_path, dict(prepared)), label, bound_error)
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            return unusable(CHIP_TIMING_IDS, f"{label}. {error}")

    return StageSpec(id="chip_sta", command=(sys.executable, "-I", "-m", "chipauto.signoff.runner", "plan.json"),
                     dependencies=("technology", "pnr", "sta"), diagnostic_inputs=("sta",),
                     timeout_s=run_count * timeout + 60, required_outputs=("sta-runs.json",),
                     prepare=prepare, assess=assess, design_returncodes=())
