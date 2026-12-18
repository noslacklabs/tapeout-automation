#!/usr/bin/env python3
import json
import re
import sys
from pathlib import Path

import klayout.db as db
import subprocess
from chipflow.targets.scl_c1d.stages.def_model import read_def
from chipflow.targets.scl_c1d.stages.cdl import generate_cdl
from chipflow.stages.library_model import parse_cdl

config = json.loads(Path("assembly_config.json").read_text(encoding="utf-8"))
top_cell = config["top_cell"]
fp = json.load(open("floorplan.json", encoding="utf-8"))

U = 1000
GRID = 10

def dbu(v):
    n = int(round(v * U))
    assert n % GRID == 0, f"off grid: {v}"
    return n

# ---------------------------------------------------------------- Parse and reconcile routed inputs
routed = read_def("routed.def", require_pins=True)
insts = [(c.master, c.x, c.y, c.name) for c in routed.components]
VIA = {"VIA12": ((-1000, -1000, 1000, 1000), (-600, -600, 600, 600), (-1000, -1000, 1000, 1000))}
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
    config["pad_models"])

# ---------------------------------------------------------------- Layout assembly
ly = db.Layout()
ly.dbu = 0.001
ly.read("frame.gds")
frame = ly.cell(config["frame_top_cell"])
lib = db.Layout()
lib.read("core.gds")
iolib = db.Layout()
iolib.read("io_pad.gds")

M1, M2, VIA1 = ly.layer(31, 0), ly.layer(33, 0), ly.layer(32, 0)
L1, L2 = ly.layer(31, 5), ly.layer(33, 5)
WIN = ly.layer(40, 0)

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

ORIGIN = {
    1: ("bottom", 340.0), 2: ("bottom", 690.0), 3: ("bottom", 1040.0), 4: ("bottom", 1390.0),
    5: ("right", 340.0), 6: ("right", 1610.0),
    7: ("top", 1390.0), 8: ("top", 1040.0), 9: ("top", 690.0), 10: ("top", 340.0),
    11: ("left", 1610.0), 12: ("left", 340.0),
}
frame_insts = {}
for inst in frame.each_inst():
    d = inst.dtrans.disp
    frame_insts[(round(d.x, 3), round(d.y, 3))] = inst

swapped = []
for p in fp["pads"]:
    side, org = ORIGIN[p["pad"]]
    key = {"bottom": (org, 300.0), "top": (org, 1700.0), "left": (300.0, org), "right": (1700.0, org)}[side]
    inst = frame_insts[key]
    old = ly.cell(inst.cell_index).name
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
for name in ("AIPAD00", "IPAD00"):
    if name not in used_cells and ly.cell(name) is not None:
        ly.cell(name).delete()

top.shapes(L1).insert(db.Text("VDD", db.Trans(230000, 1300000)))
top.shapes(L1).insert(db.Text("VSS", db.Trans(20000, 1300000)))

block_lo, block_hi = dbu(fp["block"][0]), dbu(fp["block"][1])
site = dbu(fp["site"])
GDS_OFFSET = {"MX201B": 6000}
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

filler = get_cell("FILLER2")
n_fill = 0
fill_w = 0
for master, x, y, name in insts:
    if master == "MX201B":
        assert lef_w[master] == 48000, lef_w[master]
        core.insert(db.CellInstArray(filler.cell_index(), db.Trans(x, y)))
        core.insert(db.CellInstArray(get_cell("FILLER4").cell_index(), db.Trans(x + 4000, y)))
        n_fill += 2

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

for y in rows:
    core.shapes(M1).insert(db.Box(block_lo, y, block_hi, y + 8000))
    core.shapes(M1).insert(db.Box(block_lo, y + 42000, block_hi, y + 50000))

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

def via_array(x1, y1, x2, y2):
    nx = (x2 - x1 - 1400 + 2800) // 4000
    ny = (y2 - y1 - 1400 + 2800) // 4000
    assert nx > 0 and ny > 0
    ox = (x2 - x1 - (nx * 4000 - 2800)) // 2 // GRID * GRID
    oy = (y2 - y1 - (ny * 4000 - 2800)) // 2 // GRID * GRID
    for i_ in range(nx):
        for j_ in range(ny):
            xx = x1 + ox + i_ * 4000
            yy = y1 + oy + j_ * 4000
            wr.shapes(VIA1).insert(db.Box(xx, yy, xx + 1200, yy + 1200))
    return nx * ny

FREE_LO, FREE_HI = dbu(fp["free"][0]), dbu(fp["free"][1])
n_ring_vias = 0
for (a, b) in (fp["vss_ring"], fp["vdd_ring"]):
    a, b = dbu(a), dbu(b)
    a2, b2 = 2000000 - b, 2000000 - a
    rect(M2, a, a, b, b2 + (b - a))
    rect(M2, a2, a, b2, b2 + (b - a))
    rect(M1, a, a, b2, b)
    rect(M1, a, a2, b2, b2)
    for x1, x2 in ((a, b), (a2, b2)):
        for y1, y2 in ((a, b), (a2, b2)):
            n_ring_vias += via_array(x1, y1, x2, y2)

vss_lo, vss_hi = dbu(fp["vss_ring"][0]), dbu(fp["vss_ring"][1])
vdd_lo, vdd_hi = dbu(fp["vdd_ring"][0]), dbu(fp["vdd_ring"][1])
OVER = 1000
for y in rows:
    rect(M1, vss_lo, y, block_lo, y + 8000)
    rect(M1, block_hi, y, 2000000 - vss_lo, y + 8000)
    via_array(vss_lo, y, vss_hi, y + 8000)
    via_array(2000000 - vss_hi, y, 2000000 - vss_lo, y + 8000)
    rect(M1, FREE_LO - OVER, y + 42000, block_lo, y + 50000)
    rect(M1, block_hi, y + 42000, FREE_HI + OVER, y + 50000)
    via_array(vdd_lo, y + 42000, vdd_hi, y + 50000)
    via_array(2000000 - vdd_hi, y + 42000, 2000000 - vdd_lo, y + 50000)

rect(M2, FREE_LO - 700, dbu(1140.0), vss_lo + 900, dbu(1160.0))
rect(M2, FREE_HI + 700, dbu(790.0), 2000000 - vss_lo - 900, dbu(810.0))

for p in fp["pads"]:
    lo, hi = dbu(p["term_lo"]), dbu(p["term_hi"])
    mid = (lo + hi) // 2
    px, py = dbu(p["pin_x"]), dbu(p["pin_y"])
    if p["side"] in ("bottom", "top"):
        edge = FREE_LO if p["side"] == "bottom" else FREE_HI
        sgn = 1 if p["side"] == "bottom" else -1
        jog = edge + sgn * 6000
        rect(M2, lo, edge - sgn * 600, hi, jog + sgn * 1000)
        rect(M2, min(lo, px - 1000), jog - 1000, max(hi, px + 1000), jog + 1000)
        rect(M2, px - 1000, jog, px + 1000, py + sgn * 800)
    else:
        edge = FREE_LO if p["side"] == "left" else FREE_HI
        sgn = 1 if p["side"] == "left" else -1
        xv = edge + sgn * 5000
        rect(M2, edge - sgn * 600, lo, xv + sgn * 1000, hi)
        rect(M2, xv - 1000, min(lo, py - 1000), xv + 1000, max(hi, py + 1000))
        rect(M1, xv - sgn * 1000, py - 900, px + sgn * 800, py + 900)
        rect(M1, xv - 1000, py - 1000, xv + 1000, py + 1000)
        wr.shapes(VIA1).insert(db.Box(xv - 600, py - 600, xv + 600, py + 600))
    name = p["core_port"].replace("[", "_").replace("]", "")
    if p["side"] in ("bottom", "top"):
        top.shapes(L2).insert(db.Text(name, db.Trans(px, py - sgn * 2000)))
    else:
        top.shapes(L1).insert(db.Text(name, db.Trans(px - sgn * 2000, py)))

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
m1_l = l2n.make_layer(ly_check.layer(31, 0), "m1")
via_l = l2n.make_layer(ly_check.layer(32, 0), "via")
m2_l = l2n.make_layer(ly_check.layer(33, 0), "m2")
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
pts = {"VSS": [], "VDD": []}
pts["VSS"] += [
    ("frame VSS ring", m1_l, 20.0, 1300.0),
    ("left PVSS01 pad", m2_l, 130.0, 1150.0),
    ("right PVSS01 pad", m2_l, 1870.0, 800.0),
    ("VSS ring left", m2_l, vss_mid, 1000.0),
    ("VSS ring right", m2_l, 2000.0 - vss_mid, 1000.0),
    ("VSS ring bottom", m1_l, 1000.0, vss_mid),
    ("VSS ring top", m1_l, 1000.0, 2000.0 - vss_mid),
]
pts["VDD"] += [
    ("frame VDD ring", m1_l, 230.0, 1300.0),
    ("left PVDD01 pad", m2_l, 130.0, 800.0),
    ("right PVDD01 pad", m2_l, 1870.0, 1150.0),
    ("VDD ring left", m2_l, vdd_mid, 1000.0),
    ("VDD ring right", m2_l, 2000.0 - vdd_mid, 1000.0),
    ("VDD ring bottom", m1_l, 1000.0, vdd_mid),
    ("VDD ring top", m1_l, 1000.0, 2000.0 - vdd_mid),
]
for row_i, ry in enumerate(fp["rows"]):
    for frac_name, frac in (("left", 0.001), ("middle", 0.5), ("right", 0.999)):
        rx = blo + (bhi - blo) * frac
        pts["VSS"].append((f"row {row_i} VSS rail {frac_name}", m1_l, rx, ry + 4.0))
        pts["VDD"].append((f"row {row_i} VDD rail {frac_name}", m1_l, rx, ry + 46.0))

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
