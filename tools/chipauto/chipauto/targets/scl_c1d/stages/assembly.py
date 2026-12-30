"""Assembly stage: top-level GDS assembly, CDL schematic generation, and metal-only power connectivity check."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from chipauto.config.project import ProjectConfig
from chipauto.runner.execution import (
    Artifact,
    Assessment,
    CommandResult,
    StageSpec,
    sha256_file,
)
from chipauto.runner.results import CheckResult, CheckStatus
from chipauto.stages.envelope import StageEnvelope
from chipauto.stages.evidence import unusable
from chipauto.stages.staging import copy_verified_dependency
from chipauto.targets.scl_c1d.profile import ProcessProfile
from chipauto.toolchain import Toolchain, verify_file


def _validate_nonempty(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"required output {path.name} is missing or empty")


ASSEMBLY_RUNNER_SCRIPT = """#!/usr/bin/env python3
import json
import re
import sys
from pathlib import Path

import klayout.db as db
import subprocess
from chipauto.targets.scl_c1d.stages.def_model import read_def
from chipauto.targets.scl_c1d.stages.cdl import generate_cdl
from chipauto.stages.library_model import parse_cdl

config = json.loads(Path("assembly_config.json").read_text(encoding="utf-8"))
top_cell = config["top_cell"]
fp = json.load(open("floorplan.json", encoding="utf-8"))
G = config["geometry"]  # SCL profile values, see assembly_geometry()

U = G["dbu_per_um"]
GRID = G["grid_dbu"]
DIE = G["die_dbu"]

def dbu(v):
    n = int(round(v * U))
    assert n % GRID == 0, f"off grid: {v}"
    return n

# ---------------------------------------------------------------- Parse and reconcile routed inputs
routed = read_def("routed.def", require_pins=True)
insts = [(c.master, c.x, c.y, c.name) for c in routed.components]
VIA = {name: tuple(tuple(box) for box in boxes) for name, boxes in G["vias"].items()}
wires = {"metal1": [], "metal2": []}
for wire in routed.wires:
    wires[wire.layer].append(db.Box(*wire.box))
vias = [(v.name, v.x, v.y) for v in routed.vias]
pin_shapes = [(p.layer, db.Box(*p.box)) for p in routed.pins]
with open("routed-json.log", "w", encoding="utf-8") as log:
    converted = subprocess.run([config["yosys_executable"], "-Q", "-T", "-s", "routed-json.ys"],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
if converted.returncode:
    raise RuntimeError("routed Verilog conversion failed; see routed-json.log")
cdl_text, cdl_inventory = generate_cdl(
    json.loads(Path("routed.json").read_text(encoding="utf-8")), routed, top_cell,
    fp["pads"], config["power_pads"], parse_cdl("core.cdl"), parse_cdl("io_pad.cdl"),
    config["pad_models"], config["unused_pads"])

# ---------------------------------------------------------------- Layout assembly
ly = db.Layout()
ly.dbu = G["dbu_um"]
ly.read("frame.gds")
frame = ly.cell(config["frame_top_cell"])
lib = db.Layout()
lib.read("core.gds")
iolib = db.Layout()
iolib.read("io_pad.gds")

M1, M2, VIA1 = ly.layer(*G["gds"]["metal1"]), ly.layer(*G["gds"]["metal2"]), ly.layer(*G["gds"]["via1"])
L1, L2 = ly.layer(*G["gds"]["pin_metal1"]), ly.layer(*G["gds"]["pin_metal2"])
WIN = ly.layer(*G["gds"]["window"])

top = ly.create_cell(top_cell)
top.insert(db.CellInstArray(frame.cell_index(), db.Trans()))
core = ly.create_cell(top_cell + "_core")
top.insert(db.CellInstArray(core.cell_index(), db.Trans()))
wr = ly.create_cell(top_cell + "_wires")
top.insert(db.CellInstArray(wr.cell_index(), db.Trans()))

def get_cell(name):
    c = ly.cell(name)
    if c is None:
        c = ly.create_cell(name)
        c.copy_tree(lib.cell(name))
    return c

ORIGIN = {int(slot): (side, offset) for slot, (side, offset) in G["pad_origins"].items()}
EDGE_LO, EDGE_HI = G["frame_edges_um"]
frame_insts = {}
for inst in frame.each_inst():
    d = inst.dtrans.disp
    frame_insts[(round(d.x, 3), round(d.y, 3))] = inst

swapped = []
# Unused pads keep the frame's shipped cell and only get their PAD<n> label, so LVS can tell identical ones apart.
for p in [*fp["pads"], *({"pad": u["slot"], "cell": u["cell"], "shipped": True} for u in config["unused_pads"])]:
    side, org = ORIGIN[p["pad"]]
    key = {"bottom": (org, EDGE_LO), "top": (org, EDGE_HI), "left": (EDGE_LO, org), "right": (EDGE_HI, org)}[side]
    inst = frame_insts[key]
    old = ly.cell(inst.cell_index).name
    if p.get("shipped"):
        assert old == p["cell"], (p, old)
    if old != p["cell"]:
        c = ly.cell(p["cell"])
        if c is None:
            c = ly.create_cell(p["cell"])
            c.copy_tree(iolib.cell(p["cell"]))
        inst.cell_index = c.cell_index()
        swapped.append(f"PAD{p['pad']} {old}->{p['cell']}")
    c = ly.cell(inst.cell_index)
    w = c.dbbox() and db.Region(c.shapes(WIN)).bbox()
    assert not w.empty(), p["cell"]
    pt = inst.trans * w.center()
    top.shapes(L2).insert(db.Text(f"PAD{p['pad']}", db.Trans(pt.x, pt.y)))

used_cells = {ly.cell(i.cell_index).name for i in frame.each_inst()}
for name in G["unused_frame_cells"]:
    if name not in used_cells and ly.cell(name) is not None:
        ly.cell(name).delete()

top.shapes(L1).insert(db.Text("VDD", db.Trans(*G["vdd_label_dbu"])))
top.shapes(L1).insert(db.Text("VSS", db.Trans(*G["vss_label_dbu"])))

block_lo, block_hi = dbu(fp["block"][0]), dbu(fp["block"][1])
site = dbu(fp["site"])
GDS_OFFSET = G["gds_offsets_dbu"]
lef_w = {}
m = None
for line in open("cells.lef"):
    q = line.split()
    if q and q[0].upper() == "MACRO":
        m = q[1]
    elif q and q[0].upper() == "SIZE" and m:
        lef_w.setdefault(m, int(round(float(q[1]) * U)))

byrow = {}
for master, x, y, name in insts:
    assert (x - block_lo) % site == 0, (name, x)
    assert x + lef_w[master] <= block_hi, (name, x)
    core.insert(db.CellInstArray(get_cell(master).cell_index(), db.Trans(x + GDS_OFFSET.get(master, 0), y)))
    byrow.setdefault(y, []).append((x, master))

rows = [dbu(v) for v in fp["rows"]]
assert set(byrow) <= set(rows), sorted(set(byrow) - set(rows))

filler = get_cell(G["filler_cell"])
n_fill = 0
fill_w = 0
CELL_FILL = {row["master"]: row for row in G["cell_fill"]}
for master, x, y, name in insts:
    if master in CELL_FILL:
        assert lef_w[master] == CELL_FILL[master]["width_dbu"], lef_w[master]
        for fill_cell, fill_x in CELL_FILL[master]["cells"]:
            core.insert(db.CellInstArray(get_cell(fill_cell).cell_index(), db.Trans(x + fill_x, y)))
            n_fill += 1

for y in rows:
    x = block_lo
    for cx_, master in sorted(byrow.get(y, [])) + [(block_hi, None)]:
        while x + site <= cx_:
            core.insert(db.CellInstArray(filler.cell_index(), db.Trans(x, y)))
            n_fill += 1
            fill_w += site
            x += site
        if master:
            x = cx_ + lef_w[master]

RAIL, ROW_H = G["rail_dbu"], G["row_height_dbu"]
for y in rows:
    core.shapes(M1).insert(db.Box(block_lo, y, block_hi, y + RAIL))
    core.shapes(M1).insert(db.Box(block_lo, y + ROW_H - RAIL, block_hi, y + ROW_H))

for la, boxes in wires.items():
    lay = M1 if la == "metal1" else M2
    for b in boxes:
        core.shapes(lay).insert(b)
for name, x, y in vias:
    a, b, c = VIA[name]
    core.shapes(M1).insert(db.Box(*a).moved(x, y))
    core.shapes(VIA1).insert(db.Box(*b).moved(x, y))
    core.shapes(M2).insert(db.Box(*c).moved(x, y))
for la, b in pin_shapes:
    core.shapes(M1 if la == "metal1" else M2).insert(b)

def rect(lay, x1, y1, x2, y2):
    wr.shapes(lay).insert(db.Box(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))

VP, VS, VM = G["ring_via_pitch_dbu"], G["ring_via_size_dbu"], G["ring_via_margin_dbu"]

def via_array(x1, y1, x2, y2):
    nx = (x2 - x1 - VM + (VP - VS)) // VP
    ny = (y2 - y1 - VM + (VP - VS)) // VP
    assert nx > 0 and ny > 0
    ox = (x2 - x1 - (nx * VP - (VP - VS))) // 2 // GRID * GRID
    oy = (y2 - y1 - (ny * VP - (VP - VS))) // 2 // GRID * GRID
    for i_ in range(nx):
        for j_ in range(ny):
            xx = x1 + ox + i_ * VP
            yy = y1 + oy + j_ * VP
            wr.shapes(VIA1).insert(db.Box(xx, yy, xx + VS, yy + VS))
    return nx * ny

FREE_LO, FREE_HI = dbu(fp["free"][0]), dbu(fp["free"][1])
n_ring_vias = 0
for (a, b) in (fp["vss_ring"], fp["vdd_ring"]):
    a, b = dbu(a), dbu(b)
    a2, b2 = DIE - b, DIE - a
    rect(M2, a, a, b, b2 + (b - a))
    rect(M2, a2, a, b2, b2 + (b - a))
    rect(M1, a, a, b2, b)
    rect(M1, a, a2, b2, b2)
    for x1, x2 in ((a, b), (a2, b2)):
        for y1, y2 in ((a, b), (a2, b2)):
            n_ring_vias += via_array(x1, y1, x2, y2)

vss_lo, vss_hi = dbu(fp["vss_ring"][0]), dbu(fp["vss_ring"][1])
vdd_lo, vdd_hi = dbu(fp["vdd_ring"][0]), dbu(fp["vdd_ring"][1])
OVER = G["rail_overhang_dbu"]
VDD_LO = ROW_H - RAIL
for y in rows:
    rect(M1, vss_lo, y, block_lo, y + RAIL)
    rect(M1, block_hi, y, DIE - vss_lo, y + RAIL)
    via_array(vss_lo, y, vss_hi, y + RAIL)
    via_array(DIE - vss_hi, y, DIE - vss_lo, y + RAIL)
    rect(M1, FREE_LO - OVER, y + VDD_LO, block_lo, y + ROW_H)
    rect(M1, block_hi, y + VDD_LO, FREE_HI + OVER, y + ROW_H)
    via_array(vdd_lo, y + VDD_LO, vdd_hi, y + ROW_H)
    via_array(DIE - vdd_hi, y + VDD_LO, DIE - vdd_lo, y + ROW_H)

SF, SR = G["power_strap_frame_overlap_dbu"], G["power_strap_ring_overlap_dbu"]
for strap in G["power_straps"]:
    y0, y1 = strap["y_um"]
    if strap["side"] == "left":
        rect(M2, FREE_LO - SF, dbu(y0), vss_lo + SR, dbu(y1))
    else:
        rect(M2, FREE_HI + SF, dbu(y0), DIE - vss_lo - SR, dbu(y1))

JOG_V, JOG_H = G["pad_jog_vertical_dbu"], G["pad_jog_horizontal_dbu"]
PH, PM1, PO, PP = G["pad_strap_half_dbu"], G["pad_strap_m1_half_dbu"], G["pad_strap_overlap_dbu"], G["pad_pin_overlap_dbu"]
VC, LABEL = G["via_cut_half_dbu"], G["pad_label_offset_dbu"]
for p in fp["pads"]:
    lo, hi = dbu(p["term_lo"]), dbu(p["term_hi"])
    mid = (lo + hi) // 2
    px, py = dbu(p["pin_x"]), dbu(p["pin_y"])
    if p["side"] in ("bottom", "top"):
        edge = FREE_LO if p["side"] == "bottom" else FREE_HI
        sgn = 1 if p["side"] == "bottom" else -1
        jog = edge + sgn * JOG_V
        rect(M2, lo, edge - sgn * PO, hi, jog + sgn * PH)
        rect(M2, min(lo, px - PH), jog - PH, max(hi, px + PH), jog + PH)
        rect(M2, px - PH, jog, px + PH, py + sgn * PP)
    else:
        edge = FREE_LO if p["side"] == "left" else FREE_HI
        sgn = 1 if p["side"] == "left" else -1
        xv = edge + sgn * JOG_H
        rect(M2, edge - sgn * PO, lo, xv + sgn * PH, hi)
        rect(M2, xv - PH, min(lo, py - PH), xv + PH, max(hi, py + PH))
        rect(M1, xv - sgn * PH, py - PM1, px + sgn * PP, py + PM1)
        rect(M1, xv - PH, py - PH, xv + PH, py + PH)
        wr.shapes(VIA1).insert(db.Box(xv - VC, py - VC, xv + VC, py + VC))
    name = p["core_port"].replace("[", "_").replace("]", "")
    if p["side"] in ("bottom", "top"):
        top.shapes(L2).insert(db.Text(name, db.Trans(px, py - sgn * LABEL)))
    else:
        top.shapes(L1).insert(db.Text(name, db.Trans(px - sgn * LABEL, py)))

opt = db.SaveLayoutOptions()
opt.format = "GDS2"
opt.write_context_info = False
opt.select_cell(top.cell_index())
out_gds = f"{top_cell}.gds"
ly.write(out_gds, opt)

logic = sum(lef_w[m] for m, *_ in insts)
budget = len(rows) * (block_hi - block_lo)
stats = dict(
    cells=len(insts), fillers=n_fill, routed_vias=len(vias),
    row_budget_um=budget / U, cell_width_um=logic / U, row_fill=round(logic / budget, 4),
    swapped=swapped,
)
Path("assemble.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
print(f"cells {len(insts)} fillers {n_fill} routed vias {len(vias)} row width {logic/U:.0f} of {budget/U:.0f} um, fill {100*logic/budget:.1f}%")

# ---------------------------------------------------------------- CDL generation
Path(f"{top_cell}.cdl").write_text(cdl_text, encoding="utf-8")
Path("cdl-inventory.json").write_text(json.dumps(cdl_inventory, indent=2), encoding="utf-8")

# ---------------------------------------------------------------- Metal-only power connectivity
ly_check = db.Layout()
ly_check.read(out_gds)
top_check = ly_check.cell(top_cell)
l2n = db.LayoutToNetlist(db.RecursiveShapeIterator(ly_check, top_check, []))
m1_l = l2n.make_layer(ly_check.layer(*G["gds"]["metal1"]), "m1")
via_l = l2n.make_layer(ly_check.layer(*G["gds"]["via1"]), "via")
m2_l = l2n.make_layer(ly_check.layer(*G["gds"]["metal2"]), "m2")
l2n.connect(m1_l)
l2n.connect(via_l)
l2n.connect(m2_l)
l2n.connect(m1_l, via_l)
l2n.connect(via_l, m2_l)
l2n.extract_netlist()

def probe(region, px, py):
    return l2n.probe_net(region, db.DPoint(px, py))

blo, bhi = fp["block"]
vss_mid = sum(fp["vss_ring"]) / 2.0
vdd_mid = sum(fp["vdd_ring"]) / 2.0
LAYER_REGION = {"metal1": m1_l, "metal2": m2_l}
die_um, centre = G["die_um"], G["die_um"] / 2.0
pts = {"VSS": [], "VDD": []}
for net, ring_mid in (("VSS", vss_mid), ("VDD", vdd_mid)):
    pts[net].append((f"frame {net} ring", m1_l, *G["frame_probe_um"][net]))
    pts[net] += [(probe["label"], LAYER_REGION[probe["layer"]], *probe["at_um"]) for probe in G["power_probes"] if probe["net"] == net]
    pts[net] += [
        (f"{net} ring left", m2_l, ring_mid, centre),
        (f"{net} ring right", m2_l, die_um - ring_mid, centre),
        (f"{net} ring bottom", m1_l, centre, ring_mid),
        (f"{net} ring top", m1_l, centre, die_um - ring_mid),
    ]
VSS_RAIL_Y, VDD_RAIL_Y = G["rail_probe_offsets_um"]
for row_i, ry in enumerate(fp["rows"]):
    for frac_name, frac in (("left", 0.001), ("middle", 0.5), ("right", 0.999)):
        rx = blo + (bhi - blo) * frac
        pts["VSS"].append((f"row {row_i} VSS rail {frac_name}", m1_l, rx, ry + VSS_RAIL_Y))
        pts["VDD"].append((f"row {row_i} VDD rail {frac_name}", m1_l, rx, ry + VDD_RAIL_Y))

pwr_res = {"checked": 0, "problems": []}
pwr_ids = {}
for sup, plist in pts.items():
    first_id = None
    for pname, pregion, px, py in plist:
        net_node = probe(pregion, px, py)
        pwr_res["checked"] += 1
        if net_node is None:
            pwr_res["problems"].append(f"{pname}: no metal at ({px:.1f}, {py:.1f})")
            continue
        if first_id is None:
            first_id = net_node.cluster_id
            pwr_ids[sup] = first_id
        elif net_node.cluster_id != first_id:
            pwr_res["problems"].append(f"{pname} isn't connected to the {sup} pad metal")

if pwr_ids.get("VSS") == pwr_ids.get("VDD") and "VSS" in pwr_ids:
    pwr_res["problems"].append("VDD and VSS are shorted in metal")

pwr_res["ok"] = not pwr_res["problems"]
Path("power_connect.json").write_text(json.dumps(pwr_res, indent=2), encoding="utf-8")
print(f"power by metal alone: {pwr_res['checked']} points checked, {len(pwr_res['problems'])} problems")
sys.exit(0 if pwr_res["ok"] else 1)
"""


def assembly_geometry(profile: ProcessProfile) -> dict[str, Any]:
    """Every frame and layer value the assembly script uses, from the SCL profile, in DBU where it works in DBU."""
    tg, fg, a = profile.technology_geometry, profile.frame_geometry, profile.assembly
    if tg is None or fg is None or a is None:
        raise ValueError("profile lacks technology_geometry, frame_geometry or assembly")
    per_um = round(1.0 / profile.dbu_um)
    grid = round(profile.grid_um / profile.dbu_um)

    def d(value: float, on_grid: bool = True) -> int:
        n = int(round(value * per_um))
        if abs(n - value * per_um) > 1e-6 or (on_grid and n % grid):
            raise ValueError(f"profile value {value} um is off the {profile.grid_um} um grid")
        return n

    def box(values: tuple[float, ...]) -> list[int]:
        return [d(v) for v in values]

    sides = {p.slot: p.side for p in profile.power_pads}
    policy_cells = [c for policy in profile.unused_slot_policies for c in policy.allowed_cells]
    rail = a.rail_width_um
    return {
        "dbu_um": profile.dbu_um, "dbu_per_um": per_um, "grid_dbu": grid,
        "die_um": profile.die_um, "die_dbu": d(profile.die_um),
        "gds": {"metal1": list(tg.gds_metal1), "metal2": list(tg.gds_metal2), "via1": list(tg.gds_via1),
                "pin_metal1": list(tg.gds_pin_metal1), "pin_metal2": list(tg.gds_pin_metal2), "window": list(tg.gds_window)},
        "vias": {tg.via: [box(tg.via_metal1), box(tg.via_cut), box(tg.via_metal2)]},
        "via_cut_half_dbu": d(tg.via_cut[2]),
        "gds_offsets_dbu": {name: d(v) for name, v in tg.core_gds_offsets_um.items()},
        "pad_origins": {str(s.slot): [s.side, s.offset_um] for s in profile.signal_slots},
        "frame_edges_um": [fg.free_lo_um, fg.free_hi_um],
        "unused_frame_cells": list(dict.fromkeys(policy_cells)),
        "vdd_label_dbu": [d(v, False) for v in fg.vdd_probe_um], "vss_label_dbu": [d(v, False) for v in fg.vss_probe_um],
        "frame_probe_um": {"VSS": list(fg.vss_probe_um), "VDD": list(fg.vdd_probe_um)},
        "filler_cell": a.filler_cell,
        "cell_fill": [{"master": f.master, "width_dbu": d(f.width_um),
                       "cells": [[c, d(o)] for c, o in zip(f.cells, f.offsets_um)]} for f in a.cell_fill],
        "rail_dbu": d(rail), "row_height_dbu": d(fg.row_height_um),
        "rail_probe_offsets_um": [round(rail / 2.0, 6), round(fg.row_height_um - rail / 2.0, 6)],
        "rail_overhang_dbu": d(a.rail_overhang_um),
        "ring_via_pitch_dbu": d(a.ring_via_pitch_um), "ring_via_size_dbu": d(a.ring_via_size_um),
        "ring_via_margin_dbu": d(a.ring_via_margin_um),
        "power_straps": [{"side": sides[s.slot], "y_um": list(s.y_um)} for s in a.power_straps],
        "power_strap_frame_overlap_dbu": d(a.power_strap_frame_overlap_um),
        "power_strap_ring_overlap_dbu": d(a.power_strap_ring_overlap_um),
        "pad_jog_vertical_dbu": d(a.pad_jog_vertical_um), "pad_jog_horizontal_dbu": d(a.pad_jog_horizontal_um),
        "pad_strap_half_dbu": d(a.pad_strap_half_width_um), "pad_strap_m1_half_dbu": d(a.pad_strap_m1_half_width_um),
        "pad_strap_overlap_dbu": d(a.pad_strap_overlap_um), "pad_pin_overlap_dbu": d(a.pad_pin_overlap_um),
        "pad_label_offset_dbu": d(a.pad_label_offset_um),
        "power_probes": [{"label": p.label, "net": p.net, "layer": p.layer, "at_um": list(p.at_um)} for p in a.power_probes],
    }


def assembly_stage(
    project: ProjectConfig,
    profile: ProcessProfile,
    toolchain: Toolchain,
    run_dir: Path | str,
) -> StageSpec:
    run_path = Path(run_dir).resolve()
    top_cell = project.top_cell

    def prepare(stage_dir: Path) -> StageEnvelope:
        yosys_tool = toolchain.tool("yosys")
        verify_file(yosys_tool.executable, yosys_tool.sha256)
        inputs = []
        for source, destination in (
            ("work/frame.gds", "frame.gds"), ("work/io_pad.gds", "io_pad.gds"),
            ("work/core.gds", "core.gds"), ("work/core.cdl", "core.cdl"),
            ("work/io_pad.cdl", "io_pad.cdl"), ("cells.lef", "cells.lef"),
            ("core_typ.lib", "core_typ.lib"),
        ):
            inputs.append(copy_verified_dependency(run_path, stage_dir, "technology", source, destination))
        for name in ("floorplan.json", "routed.def", "routed.v"):
            inputs.append(copy_verified_dependency(run_path, stage_dir, "pnr", name, name))
        (stage_dir / "routed-json.ys").write_text(
            f"read_liberty -lib core_typ.lib\nread_verilog routed.v\n"
            f"hierarchy -check -top {project.top}_core\nwrite_json routed.json\n",
            encoding="utf-8")
        placed = {int(p["pad"]) for p in json.loads((stage_dir / "floorplan.json").read_text(encoding="utf-8"))["pads"]}
        assembly_config = {
            "top_cell": top_cell, "frame_top_cell": profile.frame_top_cell,
            "yosys_executable": str(yosys_tool.executable),
            "power_pads": [{"slot": p.slot, "cell": p.cell} for p in profile.power_pads],
            "unused_pads": [{"slot": s.slot, "cell": s.shipped_cell} for s in profile.signal_slots if s.slot not in placed],
            "pad_models": {name: {"core_pin": p.core_pin, "pad_pin": p.pad_pin}
                           for name, p in profile.pad_cells.items()},
            "geometry": assembly_geometry(profile),
        }
        (stage_dir / "assembly_config.json").write_text(json.dumps(assembly_config, indent=2), encoding="utf-8")
        (stage_dir / "assembly_runner.py").write_text(ASSEMBLY_RUNNER_SCRIPT, encoding="utf-8")

        config_hash = sha256_file(run_path / "resolved-project.json")
        envelope_inputs = inputs
        return StageEnvelope(
            stage_id="assembly",
            adapter={"id": "chipauto.assembly", "version": "0.1.0"},
            inputs=tuple(envelope_inputs),
            tools=({"id": "yosys", "executable_sha256": yosys_tool.sha256,
                    "version_evidence": "doctor/doctor.json"},),
            configuration_sha256=config_hash,
            seed=project.resources.seed,
            threads=project.resources.threads,
            outputs=tuple(
                {"id": name, "path": name, "validator": "assembly-v1"}
                for name in (f"{top_cell}.gds", f"{top_cell}.cdl", "assemble.json", "power_connect.json", "routed.json", "cdl-inventory.json")
            ),
        )

    def assess(stage_dir: Path, result: CommandResult, artifacts: tuple[Artifact, ...]) -> Assessment:
        ids = ("assembly", "power_connectivity")
        gds_file = stage_dir / f"{top_cell}.gds"
        cdl_file = stage_dir / f"{top_cell}.cdl"
        stats_file = stage_dir / "assemble.json"
        pwr_file = stage_dir / "power_connect.json"

        input_hashes = {
            "routed_def": sha256_file(stage_dir / "routed.def"),
            "routed_verilog": sha256_file(stage_dir / "routed.v"),
            "floorplan_json": sha256_file(stage_dir / "floorplan.json"),
            "frame_gds": sha256_file(stage_dir / "frame.gds"),
            "core_gds": sha256_file(stage_dir / "core.gds"),
        }

        if not result.succeeded and not (stats_file.is_file() and pwr_file.is_file()):
            return unusable(ids, f"assembly exited {result.returncode}")

        try:
            stats = json.loads(stats_file.read_text(encoding="utf-8"))
            pwr = json.loads(pwr_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return unusable(ids, f"unreadable assembly evidence: {error}")
        if not isinstance(stats, dict) or not isinstance(pwr, dict):
            return unusable(ids, "assembly evidence must be JSON objects")

        evidence = tuple(
            Artifact(f.relative_to(run_path).as_posix(), sha256_file(f))
            for f in (gds_file, cdl_file, stats_file, pwr_file)
            if f.is_file()
        )
        evidence_artifacts = tuple(artifacts) if artifacts else evidence

        cells = stats.get("cells")
        checked_pts = pwr.get("checked")
        pwr_problems = pwr.get("problems")
        pwr_ok = pwr.get("ok")

        if type(cells) is not int or cells <= 0:
            return unusable(ids, "assemble.json reports no cells")
        if (type(checked_pts) is not int or checked_pts <= 0
                or not isinstance(pwr_problems, list) or type(pwr_ok) is not bool
                or pwr_ok != (len(pwr_problems) == 0)):
            return unusable(ids, "power_connect.json is incomplete or contradictory")

        gds_ok = gds_file.is_file() and gds_file.stat().st_size > 0
        cdl_ok = cdl_file.is_file() and cdl_file.stat().st_size > 0
        assembly_ok = gds_ok and cdl_ok
        if not result.succeeded and assembly_ok and pwr_ok:
            return unusable(ids, f"assembly exited {result.returncode} without a detected defect")

        checks = (
            CheckResult(
                "assembly",
                CheckStatus.PASS if assembly_ok else CheckStatus.FAIL,
                message=f"{cells} cells, {stats.get('fillers', 0)} fillers, {len(stats.get('swapped', []))} pad swap(s)",
                evidence=evidence_artifacts,
                input_hashes=input_hashes,
            ),
            CheckResult(
                "power_connectivity",
                CheckStatus.PASS if pwr_ok else CheckStatus.FAIL,
                message=f"{checked_pts} points checked, {len(pwr_problems)} problems",
                evidence=evidence_artifacts,
                input_hashes=input_hashes,
            ),
        )
        if not (assembly_ok and pwr_ok):
            return Assessment(checks=checks, failure_kind="design", extra_artifacts=evidence_artifacts)
        return Assessment(checks=checks, extra_artifacts=evidence_artifacts)

    return StageSpec(
        id="assembly",
        command=(sys.executable, "-I", "assembly_runner.py"),
        dependencies=("technology", "pnr"),
        timeout_s=float(max(project.resources.timeout_seconds, 1200.0)),
        required_outputs=(f"{top_cell}.gds", f"{top_cell}.cdl", "assemble.json", "power_connect.json", "routed.json", "cdl-inventory.json"),
        validators={name: _validate_nonempty for name in (f"{top_cell}.gds", f"{top_cell}.cdl", "assemble.json", "power_connect.json", "routed.json", "cdl-inventory.json")},
        prepare=prepare,
        assess=assess,
    )
