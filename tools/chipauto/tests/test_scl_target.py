"""The SCL target after Part 2: frame and layer values come from the profile.

The assembly script used to carry them as literals. These tests show, without
the confidential kit, that the profile reaches the script unchanged, and that
the new script makes exactly the same layout, probe and output calls as the
script shipped at b7bc524 when both run against a recording stand-in for
klayout.db. All values are invented ones: the profile is
``data/scl_profile_standin.toml`` and the two reference files in ``data`` carry
its numbers where the originals carried the kit's.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
import unittest.mock

from chipauto.targets.scl_c1d.profile import ProfileError, load_profile
from chipauto.targets.scl_c1d.stages.floorplan import build_floorplan
from chipauto.targets.scl_c1d.stages.assembly import ASSEMBLY_RUNNER_SCRIPT, assembly_geometry

REFERENCE = Path(__file__).parent / "data" / "scl_assembly_runner_b7bc524.py"


POSIX_ONLY = unittest.skipIf(os.name == "nt", "uses POSIX shell stand-ins for EDA tools; the open toolchain is Linux-only")


def fake_klayout(log: list) -> types.ModuleType:
    db = types.ModuleType("klayout.db")

    class Box:
        def __init__(self, *a):
            self.a = tuple(a)

        def moved(self, x, y):
            x1, y1, x2, y2 = self.a
            return Box(x1 + x, y1 + y, x2 + x, y2 + y)

        def empty(self):
            return False

        def center(self):
            return ("centre", self.a)

        def __repr__(self):
            return f"Box{self.a}"

    class Trans:
        def __init__(self, *a):
            self.a = a

        def __mul__(self, other):
            return types.SimpleNamespace(x=("tx", self.a, other), y=("ty", self.a, other))

        def __repr__(self):
            return f"Trans{self.a}"

    class Text:
        def __init__(self, name, trans):
            self.r = f"Text({name!r}, {trans!r})"

        def __repr__(self):
            return self.r

    class CellInstArray:
        def __init__(self, index, trans):
            self.r = f"Inst({index}, {trans!r})"

        def __repr__(self):
            return self.r

    class Region:
        def __init__(self, shapes):
            self.shapes = shapes

        def bbox(self):
            return Box(0, 0, 10, 10)

    class Shapes:
        def __init__(self, cell, layer):
            self.cell, self.layer = cell, layer

        def insert(self, obj):
            log.append(("shape", self.cell.name, self.layer, repr(obj)))

    class Inst:
        def __init__(self, layout, index, x, y):
            self.layout, self._index = layout, index
            self.dtrans = types.SimpleNamespace(disp=types.SimpleNamespace(x=x, y=y))
            self.trans = Trans(x, y)

        @property
        def cell_index(self):
            return self._index

        @cell_index.setter
        def cell_index(self, value):
            log.append(("swap", self.dtrans.disp.x, self.dtrans.disp.y, self.layout.cells[value].name))
            self._index = value

    class Cell:
        def __init__(self, layout, name, index):
            self.layout, self.name, self.index, self.insts = layout, name, index, []

        def cell_index(self):
            return self.index

        def insert(self, arr):
            log.append(("insert", self.name, repr(arr)))

        def shapes(self, layer):
            return Shapes(self, layer)

        def each_inst(self):
            return iter(self.insts)

        def copy_tree(self, other):
            log.append(("copy_tree", self.name, other.name))

        def delete(self):
            log.append(("delete", self.name))
            del self.layout.by_name[self.name]

        def dbbox(self):
            return True

    class Layout:
        frame_slots: list = []

        def __init__(self):
            self.cells, self.by_name, self.dbu = [], {}, None
            self.library = False

        def _new(self, name):
            cell = Cell(self, name, len(self.cells))
            self.cells.append(cell)
            self.by_name[name] = cell
            return cell

        def read(self, path):
            log.append(("read", path))
            if path == "frame.gds":
                frame = self._new("frame2mmx2mm")
                for shipped, x, y in Layout.frame_slots:
                    cell = self.by_name.get(shipped) or self._new(shipped)
                    frame.insts.append(Inst(self, cell.index, x, y))
            else:
                self.library = True

        def cell(self, key):
            if isinstance(key, int):
                return self.cells[key]
            if self.library and key not in self.by_name:
                return self._new(key)
            return self.by_name.get(key)

        def create_cell(self, name):
            log.append(("create", name))
            return self._new(name)

        def layer(self, a, b):
            return f"{a}/{b}"

        def write(self, path, options):
            log.append(("write", path, options.format, options.write_context_info, options.selected))
            Path(path).write_bytes(b"GDS")

    class SaveLayoutOptions:
        def select_cell(self, index):
            self.selected = index

    class LayoutToNetlist:
        def __init__(self, iterator):
            pass

        def make_layer(self, layer, name):
            log.append(("make_layer", layer, name))
            return name

        def connect(self, *a):
            log.append(("connect", a))

        def extract_netlist(self):
            pass

        def probe_net(self, region, point):
            log.append(("probe", region, round(point.x, 6), round(point.y, 6)))
            return types.SimpleNamespace(cluster_id=1 if point.x < 1000 else 2)

    class DPoint:
        def __init__(self, x, y):
            self.x, self.y = x, y

    for name, value in dict(Box=Box, Trans=Trans, Text=Text, CellInstArray=CellInstArray, Region=Region,
                            Layout=Layout, SaveLayoutOptions=SaveLayoutOptions, LayoutToNetlist=LayoutToNetlist,
                            RecursiveShapeIterator=lambda *a: None, DPoint=DPoint).items():
        setattr(db, name, value)
    return db


def routed_model():
    """A small S8-shaped core: cells on the site grid, one MX201B, wires, vias and pins."""
    U = 1000
    lo, site, rows = 360000, 4000, [360000 + i * 100000 for i in range(12)]
    comps = [types.SimpleNamespace(master=m, x=lo + k * site, y=rows[r], name=f"u{i}")
             for i, (m, k, r) in enumerate((("INVR01", 0, 0), ("MX201B", 10, 0), ("NAND02", 3, 2), ("DFFR01", 40, 5)))]
    wires = [types.SimpleNamespace(layer="metal1", box=(400000, 400000, 401800, 500000), net="a"),
             types.SimpleNamespace(layer="metal2", box=(420000, 410000, 520000, 412000), net="b")]
    vias = [types.SimpleNamespace(name="VIA12", x=401000, y=411000)]
    pins = [types.SimpleNamespace(layer="metal2", box=(361000, 600000, 363000, 602000))]
    return types.SimpleNamespace(components=comps, wires=wires, vias=vias, pins=pins), rows, U


class SclFloorplanTests(unittest.TestCase):
    def test_unused_slots_are_skipped(self):
        profile = load_profile()
        plan = {"pads": [{"slot": 1, "kind": "signal", "side": "bottom", "offset_um": 340.0, "port": "a",
                          "direction": "input", "cell": "PADX", "driver": "none"},
                         {"slot": 2, "kind": "signal", "side": "bottom", "offset_um": 690.0, "unused": "shipped-input-pad-open"}]}
        with tempfile.TemporaryDirectory() as tmp:
            lef = Path(tmp) / "cells.lef"
            lef.write_text("MACRO X\n  SIZE 8.0 BY 50.0 ;\nEND X\n")
            floorplan, _ = build_floorplan(plan, profile, {"PADX": (1.0, 3.0)}, lef)
        self.assertEqual([p["pad"] for p in floorplan["pads"]], [1])


@POSIX_ONLY
class SclAssemblyEquivalenceTests(unittest.TestCase):
    def test_profile_values_reach_the_assembly_script(self):
        g = assembly_geometry(load_profile())
        self.assertEqual((g["dbu_per_um"], g["grid_dbu"], g["die_dbu"], g["dbu_um"]), (1000, 10, 2000000, 0.001))
        self.assertEqual(g["vias"], {"VIA12": [[-1000, -1000, 1000, 1000], [-600, -600, 600, 600], [-1000, -1000, 1000, 1000]]})
        self.assertEqual(g["gds"], {"metal1": [31, 0], "metal2": [33, 0], "via1": [32, 0], "pin_metal1": [31, 5],
                                    "pin_metal2": [33, 5], "window": [40, 0]})
        self.assertEqual({int(k): tuple(v) for k, v in g["pad_origins"].items()}, {
            1: ("bottom", 340.0), 2: ("bottom", 690.0), 3: ("bottom", 1040.0), 4: ("bottom", 1390.0),
            5: ("right", 340.0), 6: ("right", 1610.0), 7: ("top", 1390.0), 8: ("top", 1040.0),
            9: ("top", 690.0), 10: ("top", 340.0), 11: ("left", 1610.0), 12: ("left", 340.0)})
        self.assertEqual(g["frame_edges_um"], [300.0, 1700.0])
        self.assertEqual((g["rail_dbu"], g["row_height_dbu"] - g["rail_dbu"], g["row_height_dbu"]), (8000, 42000, 50000))
        self.assertEqual(g["rail_probe_offsets_um"], [4.0, 46.0])
        self.assertEqual((g["ring_via_pitch_dbu"], g["ring_via_size_dbu"], g["ring_via_margin_dbu"]), (4000, 1200, 1400))
        self.assertEqual((g["vdd_label_dbu"], g["vss_label_dbu"]), ([230000, 1300000], [20000, 1300000]))
        self.assertEqual(g["gds_offsets_dbu"], {"MX201B": 6000})
        self.assertEqual(g["unused_frame_cells"], ["AIPAD00", "IPAD00"])

    def run_script(self, source: str, geometry: dict) -> tuple[list, dict, dict]:
        log: list = []
        db = fake_klayout(log)
        klayout = types.ModuleType("klayout")
        klayout.db = db
        routed, rows, _ = routed_model()
        def_model = types.ModuleType("def_model")
        def_model.read_def = lambda path, require_pins=False: routed
        cdl = types.ModuleType("cdl")
        cdl.generate_cdl = lambda *a: ("* cdl\n", {"instances": 4})
        library = types.ModuleType("library_model")
        library.parse_cdl = lambda path: {}
        profile = load_profile()
        db.Layout.frame_slots = [(s.shipped_cell, *({"bottom": (s.offset_um, 300.0), "top": (s.offset_um, 1700.0),
                                                     "left": (300.0, s.offset_um), "right": (1700.0, s.offset_um)}[s.side]))
                                 for s in profile.signal_slots]
        modules = {"klayout": klayout, "klayout.db": db,
                   "chipauto.targets.scl_c1d.stages.def_model": def_model,
                   "chipauto.targets.scl_c1d.stages.cdl": cdl, "chipauto.stages.library_model": library}
        with tempfile.TemporaryDirectory() as tmp, _patched_modules(modules), _cwd(tmp):
            Path("assembly_config.json").write_text(json.dumps({
                "top_cell": "OS0000", "frame_top_cell": "frame2mmx2mm", "yosys_executable": "/bin/true",
                "power_pads": [], "pad_models": {}, "unused_pads": [], "geometry": geometry}))
            Path("routed.json").write_text("{}")
            Path("cells.lef").write_text("".join(f"MACRO {m}\n  SIZE {w} BY 50.0 ;\n" for m, w in
                                                 (("INVR01", 8.0), ("MX201B", 48.0), ("NAND02", 12.0), ("DFFR01", 44.0))))
            pads = [dict(pad=1, cell="OPAD04", side="bottom", term_lo=338.9, term_hi=341.1, pin_x=340.0, pin_y=330.0, core_port="q[0]"),
                    dict(pad=6, cell="IPAD2D", side="right", term_lo=1609.0, term_hi=1611.0, pin_x=1670.0, pin_y=1610.0, core_port="d"),
                    dict(pad=8, cell="IPAD30", side="top", term_lo=1038.9, term_hi=1041.1, pin_x=1040.0, pin_y=1670.0, core_port="clk"),
                    dict(pad=12, cell="OPAD04", side="left", term_lo=338.9, term_hi=341.1, pin_x=330.0, pin_y=340.0, core_port="q[1]")]
            Path("floorplan.json").write_text(json.dumps(dict(
                pads=pads, block=[360.0, 1640.0], site=4.0, rows=[r / 1000 for r in rows], free=[300.0, 1700.0],
                vss_ring=[308.0, 324.0], vdd_ring=[327.0, 343.0])))
            code = None
            try:
                exec(compile(source, "assembly_runner.py", "exec"), {"__name__": "__main__"})
            except SystemExit as stop:
                code = stop.code
            log.append(("exit", code))
            return log, json.loads(Path("assemble.json").read_text()), json.loads(Path("power_connect.json").read_text())

    def test_new_script_behaves_exactly_like_the_b7bc524_script(self):
        geometry = assembly_geometry(load_profile())
        old_log, old_stats, old_power = self.run_script(REFERENCE.read_text(), geometry)
        new_log, new_stats, new_power = self.run_script(ASSEMBLY_RUNNER_SCRIPT, geometry)
        self.assertGreater(len(old_log), 300)
        self.assertEqual(new_stats, old_stats)
        self.assertEqual(new_power, old_power)
        self.assertEqual(len(new_log), len(old_log))
        for i, (old, new) in enumerate(zip(old_log, new_log)):
            self.assertEqual(new, old, f"call {i} differs")

    def test_changing_the_profile_changes_the_layout(self):
        geometry = assembly_geometry(load_profile())
        changed = dict(geometry, rail_dbu=9000)
        old_log, *_ = self.run_script(ASSEMBLY_RUNNER_SCRIPT, geometry)
        new_log, *_ = self.run_script(ASSEMBLY_RUNNER_SCRIPT, changed)
        self.assertNotEqual(old_log, new_log)


@contextlib.contextmanager
def _patched_modules(modules: dict):
    saved = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


@contextlib.contextmanager
def _cwd(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)



class SclPnrScriptTests(unittest.TestCase):
    def test_pnr_tcl_matches_the_b7bc524_script(self):
        from chipauto.targets.scl_c1d.stages.pnr import _pnr_tcl_script
        reference = (Path(__file__).parent / "data" / "scl_pnr_b7bc524.tcl").read_text()
        self.assertEqual(_pnr_tcl_script("OS0000_core", "clk", load_profile()), reference)

    def test_pnr_values_come_from_the_profile(self):
        import dataclasses
        from chipauto.targets.scl_c1d.stages.pnr import _pnr_tcl_script
        profile = load_profile()
        changed = dataclasses.replace(profile, pnr=dataclasses.replace(profile.pnr, padding_master="NND999"))
        self.assertIn("-masters NND999 -left 1", _pnr_tcl_script("t", "c", changed))



class PrivateProfileTests(unittest.TestCase):
    """The real profile is private: without it, SCL commands say so and nothing else breaks."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="no-profile-"))
        patcher = unittest.mock.patch.dict(os.environ, {"CHIPAUTO_SCL_PROFILE": str(self.tmp / "missing.toml")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_error_names_the_file_and_the_variable(self):
        with self.assertRaisesRegex(ProfileError, r"private and was not found at .*missing\.toml; set CHIPAUTO_SCL_PROFILE"):
            load_profile()

    def test_scl_init_stops_before_writing_and_librelane_init_works(self):
        from chipauto.scaffold import ScaffoldError, init_project
        with self.assertRaisesRegex(ScaffoldError, "SCL profile is private"):
            init_project(self.tmp / "scl", "scl_c1d")
        self.assertFalse((self.tmp / "scl").exists())
        self.assertTrue(init_project(self.tmp / "open", "librelane"))

    def test_the_guide_still_answers(self):
        from chipauto.guide import questions
        self.assertIn("scl_c1d", json.dumps(questions()))

    def test_importing_the_cli_does_not_need_the_profile(self):
        import subprocess
        import chipauto
        code = subprocess.run([sys.executable, "-c", "import chipauto.cli"], cwd=Path(chipauto.__file__).parents[1])
        self.assertEqual(code.returncode, 0)


if __name__ == "__main__":
    unittest.main()
