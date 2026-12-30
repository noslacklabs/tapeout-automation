"""Density check: passing and planted failing layouts for each open process. Needs the klayout package."""
import os
from pathlib import Path
import random
import tempfile
import unittest

try:
    import klayout.db as kdb
except ImportError:
    kdb = None
from chipauto.signoff import density

DIE = 1400.0        # um; wide enough for several 700 and 800 um windows
PITCH = 20.0
PDKS = ("sky130A", "gf180mcuD", "ihp-sg13g2")


def middle(pdk, layer):
    """A share of the area inside every limit for this layer."""
    rules = [r for r in density.PROCESSES[pdk].rules if r.layer == layer]
    low = max([r.minimum for r in rules if r.minimum is not None], default=0.0)
    high = min([r.maximum for r in rules if r.maximum is not None], default=1.0)
    return (low + high) / 2


@unittest.skipIf(kdb is None, "klayout package not installed")
class DensityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, pdk, change=None, hole=None, dummy=False, name="chip", die=DIE):
        """Stripes on every layer at a legal share; ``change`` sets one layer's share, ``hole`` clears or fills a square."""
        layout = kdb.Layout()
        layout.dbu = 0.001
        top = layout.create_cell(name)
        top.shapes(layout.layer(255, 0)).insert(kdb.DBox(0, 0, die, die))
        for layer, spec in density.PROCESSES[pdk].layers.items():
            share = (change or {}).get(layer, middle(pdk, layer))
            region = kdb.Region()
            for i in range(int(die / PITCH)):
                region.insert(kdb.DBox(0, i * PITCH, die, (i + share) * PITCH).to_itype(0.001))
            if hole and hole[0] == layer:
                square = kdb.Region(kdb.DBox(*hole[1]).to_itype(0.001))
                region = region - square if hole[2] == "clear" else region + square
            top.shapes(layout.layer(*spec.add[-1 if dummy else 0])).insert(region)
        path = Path(self.tmp.name) / "chip.gds"
        layout.write(str(path))
        return path

    def run_die(self, path, pdk, **kwargs):
        return density.check_layout(path, pdk, "chip", scope="die", **kwargs)

    def test_passing_layout(self):
        for pdk in PDKS:
            for dummy in (False, True):           # the same shapes as drawing, then as fill
                with self.subTest(pdk=pdk, fill=dummy):
                    report = self.run_die(self.write(pdk, dummy=dummy), pdk, die_um=(DIE, DIE))
                    self.assertEqual(report.status, "PASS", report.message)
                    for row in report.rows:
                        self.assertAlmostEqual(row.lowest, middle(pdk, row.layer), delta=0.012)

    def test_every_whole_die_limit_is_enforced(self):
        """Move one layer just past one limit: only that layer's rules may fail."""
        for pdk in PDKS:
            for rule in density.PROCESSES[pdk].rules:
                if rule.window_um:
                    continue
                for limit, delta in ((rule.minimum, -0.02), (rule.maximum, 0.02)):
                    if limit is None:
                        continue
                    with self.subTest(pdk=pdk, rule=rule.name, share=round(limit + delta, 2)):
                        report = self.run_die(self.write(pdk, {rule.layer: limit + delta}), pdk)
                        self.assertEqual(report.status, "FAIL")
                        bad = {r.rule: r.layer for r in report.rows if not r.ok}
                        self.assertIn(rule.name, bad)
                        self.assertEqual(set(bad.values()), {rule.layer})

    def test_local_hole_and_local_block(self):
        """A 600 um square passes the whole-die rule but breaks the window rule there, and the report says where."""
        for pdk, layer, fill, rule in (("ihp-sg13g2", "Metal3", "clear", "M3Fil.h/k"), ("ihp-sg13g2", "Metal3", "solid", "M3Fil.h/k"),
                                       ("sky130A", "met2", "clear", "met2 700 um window"), ("sky130A", "met2", "solid", "met2 700 um window")):
            with self.subTest(pdk=pdk, fill=fill):
                square = (DIE - 600, DIE - 600, DIE, DIE)
                report = self.run_die(self.write(pdk, hole=(layer, square, fill)), pdk)
                bad = [r for r in report.rows if not r.ok]
                self.assertEqual([r.rule for r in bad], [rule])
                x, y, w, h = bad[0].worst_um
                self.assertTrue(x <= square[0] and y <= square[1] and x + w >= DIE and y + h >= DIE, bad[0].worst_um)

    def test_slits_are_subtracted_on_ihp(self):
        path = self.write("ihp-sg13g2")
        layout = kdb.Layout()
        layout.read(str(path))
        layout.top_cell().shapes(layout.layer(8, 24)).insert(kdb.DBox(0, 0, DIE, DIE / 2))
        layout.write(str(path))
        row = next(r for r in self.run_die(path, "ihp-sg13g2").rows if r.rule == "M1.j/k")
        self.assertAlmostEqual(row.lowest, middle("ihp-sg13g2", "Metal1") / 2, delta=0.01)

    def test_macro_scope_warns_and_never_fails(self):
        path = self.write("sky130A", {"met5": 0.0})
        report = density.check_layout(path, "sky130A", "chip")
        self.assertEqual(report.status, "WARN")
        self.assertIn("met5 whole die 0.0% is under 45%", report.message)
        self.assertEqual(density.check_layout(self.write("sky130A"), "sky130A", "chip").status, "PASS")

    def test_missing_or_inconsistent_evidence_is_not_run(self):
        good = self.write("gf180mcuD")
        empty = Path(self.tmp.name) / "empty.gds"
        empty.write_bytes(b"")
        broken = Path(self.tmp.name) / "broken.gds"
        broken.write_bytes(good.read_bytes()[:200])
        cases = {"absent": (Path(self.tmp.name) / "none.gds", "gf180mcuD", {}), "empty": (empty, "gf180mcuD", {}),
                 "truncated": (broken, "gf180mcuD", {}), "die size": (good, "gf180mcuD", {"die_um": (DIE, DIE + 1)}),
                 "unknown process": (good, "sky999", {})}
        for label, (path, pdk, kwargs) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.run_die(path, pdk, **kwargs).status, "NOT RUN")
        self.assertEqual(density.check_layout(good, "gf180mcuD", "other", scope="die").status, "NOT RUN")
        self.assertEqual(self.run_die(good, "sky130A").status, "NOT RUN")      # gf180 shapes, sky130 rules

    def test_against_counting_squares(self):
        """Overlapping rectangles in nested, rotated cells: compare with a direct count on a 1 um grid."""
        rng = random.Random(7)
        n, pdk = 210, "sky130A"
        layout = kdb.Layout()
        layout.dbu = 0.001
        top, child = layout.create_cell("chip"), layout.create_cell("child")
        met1 = layout.layer(68, 20)
        grid = [[False] * n for _ in range(n)]
        boxes = [(x, y, x + rng.randint(1, 20), y + rng.randint(1, 20)) for x, y in ((rng.randint(0, 40), rng.randint(0, 40)) for _ in range(12))]
        for b in boxes:
            child.shapes(met1).insert(kdb.DBox(*b))
        for _ in range(9):
            dx, dy, turn = rng.randint(65, 140), rng.randint(65, 140), rng.choice((0, 90, 180, 270))
            place = kdb.DTrans(turn // 90, False, dx, dy)
            top.insert(kdb.DCellInstArray(child.cell_index(), place))
            for b in boxes:
                p = kdb.DBox(*b).transformed(place)
                for gy in range(round(p.bottom), round(p.top)):
                    for gx in range(round(p.left), round(p.right)):
                        grid[gy][gx] = True
        top.shapes(layout.layer(255, 0)).insert(kdb.DBox(0, 0, n, n))
        path = Path(self.tmp.name) / "random.gds"
        layout.write(str(path))
        row = next(r for r in self.run_die(path, pdk).rows if r.rule == "met1 whole die")
        self.assertAlmostEqual(row.lowest, sum(map(sum, grid)) / n**2, places=12)


GF_CASES = os.environ.get("CHIPAUTO_TEST_GF180_DENSITY")   # .../klayout/drc/testing/testcases/unit/density


@unittest.skipIf(kdb is None or not GF_CASES, "CHIPAUTO_TEST_GF180_DENSITY not set")
class FoundryCases(unittest.TestCase):
    def test_gf180_deck_layouts(self):
        """The pass and fail layouts that ship with the gf180 rule deck get the verdict in their folder name."""
        names = {"MT.3": None, "MT30.7": None, "M5.4": "M5.4/MT.3"}    # MT rules ship for other metal options
        seen = 0
        for gds in sorted(Path(GF_CASES).glob("*/*/*.gds")):
            rule, verdict = gds.parts[-3], gds.parts[-2]
            wanted = names.get(rule, rule)
            if wanted is None:
                continue
            with self.subTest(gds.name):
                layout = kdb.Layout()
                layout.read(str(gds))
                report = density.check_layout(gds, "gf180mcuC", layout.top_cell().name, scope="die")
                row = next(r for r in report.rows if r.rule == wanted)
                self.assertEqual(row.ok, verdict == "pass", row)
                seen += 1
        self.assertEqual(seen, 12)


if __name__ == "__main__":
    unittest.main()
