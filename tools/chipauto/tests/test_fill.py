"""Layer fill: legal rectangles, the IHP fill script, and the check that fill changed nothing else."""
import importlib
from pathlib import Path
import random
import tempfile
import unittest

try:
    import klayout.db as kdb
except ImportError:
    kdb = None
from chipauto.runner.results import CheckStatus
from chipauto.signoff import density, fill
from chipauto.signoff.evidence import Evidence

PDK = "ihp-sg13g2"
METAL2 = fill.RULES[PDK]["Metal2"]


def layout_with(shapes, size=100.0):
    """A one-cell layout with a die outline; shapes: [(layer pair, [boxes in um])]."""
    layout = kdb.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("chip")
    top.shapes(layout.layer(189, 4)).insert(kdb.DBox(0, 0, size, size))
    for pair, boxes in shapes:
        for box in boxes:
            top.shapes(layout.layer(*pair)).insert(kdb.DBox(*box))
    return layout, top


def wires(seed, count=60, size=100.0):
    """Random wires on the 5 nm grid, both directions, some touching the die edge."""
    pick, found = random.Random(seed), []
    for _ in range(count):
        x, y = (pick.randrange(0, 19000) * 0.005 for _ in "xy")
        w, h = pick.choice(((0.2, 5.0), (0.2, 40.0), (12.0, 0.2), (30.0, 0.42)))
        found.append((x, y, min(size, x + w), min(size, y + h)))
    return found


@unittest.skipIf(kdb is None, "the klayout package is not installed")
class BarsTest(unittest.TestCase):
    def test_fill_is_legal_around_random_wires(self):
        for seed in range(6):
            for gap in (0.42, 0.7, 2.0):
                with self.subTest(seed=seed, gap=gap):
                    layout, top = layout_with([((10, 0), wires(seed)), ((10, 23), [(40, 40, 55, 50)]), ((26, 0), [(70, 70, 75, 75)])])
                    box = kdb.DBox(0.42, 0.42, 99.58, 99.58).to_itype(layout.dbu)
                    bars = fill.bars(kdb, layout, top, METAL2, box, gap)
                    self.assertGreater(bars.count(), 100)
                    self.assertTrue((bars - kdb.Region(box)).is_empty())
                    self.assertEqual([p for p in bars.each() if not p.is_box()], [])
                    self.assertTrue(all(v % 5 == 0 for p in bars.each() for b in (p.bbox(),) for v in (b.left, b.bottom, b.right, b.top)))
                    top.shapes(layout.layer(10, 22)).insert(bars)
                    self.assertEqual(fill._illegal(kdb, layout, METAL2, bars), [])

    def test_smaller_gap_gives_more_metal(self):
        layout, top = layout_with([((10, 0), wires(1))])
        box = kdb.DBox(0.42, 0.42, 99.58, 99.58).to_itype(layout.dbu)
        areas = [fill.bars(kdb, layout, top, METAL2, box, gap).area() for gap in (2.0, 1.0, 0.42)]
        self.assertEqual(areas, sorted(areas))
        self.assertGreater(areas[-1], 1.3 * areas[0])

    def test_no_room_gives_no_fill(self):
        layout, top = layout_with([((10, 0), [(0, y, 100, y + 0.5) for y in range(100)])])   # 0.5 um between wires
        self.assertTrue(fill.bars(kdb, layout, top, METAL2, top.bbox(), 0.42).is_empty())


@unittest.skipIf(kdb is None, "the klayout package is not installed")
class CompareTest(unittest.TestCase):
    BASE = [((10, 0), [(10, 10, 12, 60)]), ((8, 0), [(0, 0, 50, 1)]), ((8, 22), [(60, 60, 62, 62)])]
    GOOD = ((10, 22), [(20, 20, 23, 23), (23.42, 20, 26, 23)])

    def compare(self, change, label="a"):
        with tempfile.TemporaryDirectory() as tmp:
            before, after = Path(tmp) / "before.gds", Path(tmp) / "after.gds"
            for path, shapes, text in ((before, self.BASE, "a"), (after, change, label)):
                layout, top = layout_with(shapes)
                top.shapes(layout.layer(8, 25)).insert(kdb.Text(text, 10, 10))
                layout.write(str(path))
            return fill.compare(before, after, PDK, "chip")

    def test_added_fill_passes(self):
        self.assertEqual(self.compare([*self.BASE, self.GOOD]), ([], "2 fill shapes on 1 layers"))

    def test_nothing_added(self):
        self.assertEqual(self.compare(self.BASE), ([], "0 fill shapes on 0 layers"))

    def test_other_changes_are_found(self):
        drawn, m1, old_fill = self.BASE
        for name, change, label, words in (
                ("wire moved", [((10, 0), [(10.005, 10, 12, 60)]), m1, old_fill, self.GOOD], "a", "layer 10/0 changed"),
                ("wire lost", [m1, old_fill, self.GOOD], "a", "layer 10/0 changed"),
                ("new drawn layer", [*self.BASE, ((30, 0), [(1, 1, 2, 2)])], "a", "layer 30/0 changed"),
                ("frame left behind", [*self.BASE, ((39, 0), [(1, 1, 2, 2)])], "a", "layer 39/0 changed"),
                ("old fill lost", [drawn, m1, self.GOOD], "a", "fill that was on layer 8/22 is gone"),
                ("label changed", [*self.BASE, self.GOOD], "b", "labels on layer 8/25 changed")):
            with self.subTest(name):
                self.assertIn(words, "; ".join(self.compare(change, label)[0]))

    def test_illegal_fill_is_found(self):
        for box, words in (((20, 20, 20.9, 23), "narrower than 1 um"), ((20, 20, 25.1, 23), "longer than 5 um"),
                           ((12.4, 20, 14, 23), "closer than 0.42 um to drawn"), ((11, 20, 14, 23), "on drawn shapes")):
            with self.subTest(words):
                self.assertIn(words, "; ".join(self.compare([*self.BASE, ((10, 22), [box])])[0]))
        close = ((10, 22), [(20, 20, 22, 22), (22.4, 20, 24, 22)])
        self.assertIn("closer than 0.42 um to other fill", "; ".join(self.compare([*self.BASE, close])[0]))


@unittest.skipIf(kdb is None, "the klayout package is not installed")
class IhpScriptTest(unittest.TestCase):
    """The script around the PDK's macros, with a stand-in for them that leaves one metal layer short."""
    @classmethod
    def setUpClass(cls):
        cls.script = importlib.import_module("chipauto.targets.librelane.fill_ihp")

    def run_script(self, seal=(), count=60):
        layout, top = layout_with([((10, 0), wires(3, count)), ((39, 0), seal)])
        seen = []

        def play(path):
            holes = kdb.Region(top.begin_shapes_rec(layout.layer(39, 0))).merged().holes()
            seen.append((path.name, holes.bbox().to_dtype(layout.dbu)))
            name = path.stem.rsplit("_", 1)[1]
            for layer, rule in fill.RULES[PDK].items():
                if not {"ActGatP": layer in ("Activ", "GatPoly"), "Metal": layer.startswith("Metal"),
                        "TopMetal": layer.startswith("Top")}[name]:
                    continue
                cell = layout.create_cell(f"{layer}_FILL")
                # Squares in the middle of a 10 um pitch: 42 percent, and 4 percent on Metal2.
                side = 2.0 if layer == "Metal2" else 6.5
                cell.shapes(layout.layer(*rule.fill)).insert(kdb.DBox(0, 0, side, side))
                box = holes.bbox()
                top.insert(kdb.CellInstArray(cell.cell_index(), kdb.Trans(box.left, box.bottom), kdb.Vector(10000, 0),
                                             kdb.Vector(0, 10000), 10, 10))
        lines = self.script.run(layout, top, Path("macros"), play)
        return layout, top, seen, lines

    def test_temporary_frame_and_short_layer(self):
        layout, top, seen, lines = self.run_script()
        self.assertEqual([n for n, _ in seen], [f"sg13g2_filler_{n}.lym" for n in ("ActGatP", "Metal", "TopMetal")])
        self.assertEqual([round(b.left, 3) for _, b in seen], [1.1, 0.42, 3.0])
        self.assertTrue(kdb.Region(top.begin_shapes_rec(layout.layer(39, 0))).is_empty())
        self.assertEqual([line for line in lines if "chipauto's fill" in line], [line for line in lines if line.startswith("Metal2")])
        rows, _ = density.measure(kdb, layout, top, density.PROCESSES[PDK], "Metal2")
        self.assertTrue(all(r.ok for r in rows), rows)
        self.assertFalse(any(c.name == "Metal2_FILL" for c in layout.each_cell()))
        added = kdb.Region(top.begin_shapes_rec(layout.layer(10, 22)))
        self.assertEqual(fill._illegal(kdb, layout, METAL2, added), [])

    def test_the_gap_shrinks_until_the_limits_are_met(self):
        gaps = []
        for count in (60, 260):
            layout, top, _, lines = self.run_script(count=count)
            line = next(line for line in lines if line.startswith("Metal2"))
            gaps.append(float(line.split("fill, ")[1].split()[0]))
            rows, _ = density.measure(kdb, layout, top, density.PROCESSES[PDK], "Metal2")
            self.assertTrue(all(r.ok for r in rows), rows)
        self.assertGreaterEqual(gaps[0], 1.5)
        self.assertLess(gaps[1], gaps[0])

    def test_a_real_seal_ring_is_kept_and_respected(self):
        ring = [(5, 5, 95, 6), (5, 94, 95, 95), (5, 5, 6, 95), (94, 5, 95, 95)]
        layout, top, seen, _ = self.run_script(ring)
        self.assertEqual([round(b.left, 3) for _, b in seen], [6.0, 6.0, 6.0])
        self.assertEqual(kdb.Region(top.begin_shapes_rec(layout.layer(39, 0))).merged().area(), (90 * 90 - 88 * 88) * 10**6)
        added = kdb.Region(top.begin_shapes_rec(layout.layer(10, 22))).bbox().to_dtype(layout.dbu)
        self.assertGreaterEqual(min(added.left, added.bottom), 6.0)
        self.assertLessEqual(max(added.right, added.top), 94.0)


@unittest.skipIf(kdb is None, "the klayout package is not installed")
class OtherProcessTest(unittest.TestCase):
    """sky130A and gf180mcuD: legal fill, planted errors, and the script that fills short layers."""
    # process: layer, neighbour layer, size of a legal square, and its spacing
    CASES = {"sky130A": ("met1", (76, 20), 1.0, 0.2), "gf180mcuD": ("Metal2", (34, 0), 2.0, 1.2)}

    def test_bars_are_legal(self):
        for pdk, (name, beside, _, gap) in self.CASES.items():
            rule = fill.RULES[pdk][name]
            for seed in range(4):
                with self.subTest(pdk, seed=seed):
                    layout, top = layout_with([(rule.drawn[0], wires(seed)), (beside, [(40, 40, 55, 50)])])
                    bars = fill.bars(kdb, layout, top, rule, top.bbox(), gap)
                    self.assertGreater(bars.count(), 50)
                    top.shapes(layout.layer(*rule.fill)).insert(bars)
                    self.assertEqual(fill._illegal(kdb, layout, rule, bars), [])
                    if rule.minimum == rule.maximum:
                        self.assertEqual({(p.bbox().width(), p.bbox().height()) for p in bars.each()}, {(2000, 2000)})

    def test_squares_of_one_size_are_packed(self):
        layout, top = layout_with([])
        bars = fill.bars(kdb, layout, top, fill.RULES["gf180mcuD"]["Metal2"], top.bbox(), 1.2)
        self.assertGreater(bars.area() / top.bbox().area(), 0.36)          # at most (2.0 / 3.2)^2 = 39 percent

    def test_planted_errors_are_found(self):
        for pdk, (name, beside, size, gap) in self.CASES.items():
            rule = fill.RULES[pdk][name]
            drawn = [(rule.drawn[0], [(10, 10, 12, 60)]), (beside, [(50, 10, 52, 60)])]
            away = dict(rule.others)[beside]
            small, wide = rule.minimum - 0.05, rule.maximum + 0.05
            for what, boxes, words in (
                    ("legal", [(20, 20, 20 + size, 20 + size), (20 + size + gap, 20, 20 + 2 * size + gap, 20 + size)], None),
                    ("narrow", [(20, 20, 20 + small, 20 + size)], "narrower"),
                    ("long", [(20, 20, 20 + wide, 20 + size)], "longer"),
                    ("fill to fill", [(20, 20, 20 + size, 20 + size), (20 + size + rule.space - 0.05, 20, 25 + size, 20 + size)], "to other fill"),
                    ("near a wire", [(12 + rule.distance - 0.05, 20, 12 + rule.distance + size, 20 + size)], "to drawn shapes"),
                    ("on a wire", [(11, 20, 11 + size, 20 + size)], "on drawn shapes"),
                    ("near another layer", [(52 + away - 0.05, 20, 52 + away + size, 20 + size)], f"to layer {beside[0]}/{beside[1]}"),
                    ("on another layer", [(50.1, 20, 50.1 + size, 20 + size)], f"to layer {beside[0]}/{beside[1]}")):
                with self.subTest(pdk, what=what), tempfile.TemporaryDirectory() as tmp:
                    files = Path(tmp) / "before.gds", Path(tmp) / "after.gds"
                    for path, shapes in zip(files, (drawn, [*drawn, (rule.fill, boxes)])):
                        layout_with(shapes)[0].write(str(path))
                    problems = "; ".join(fill.compare(*files, pdk, "chip")[0])
                    if words:
                        self.assertIn(words, problems)
                    else:
                        self.assertEqual(problems, "")

    def test_a_short_layer_is_refilled_and_the_better_fill_stays(self):
        script = importlib.import_module("chipauto.targets.librelane.fill_pdk")
        everywhere = [((n, 98), [(0, 0, 100, 100)]) for n in (68, 69)]     # leaves chipauto no room
        # The PDK's squares, um, on a 10 um pitch.
        for share, blocked, own in ((0.5, [], True), (7.0, [], False), (0.5, everywhere, False)):
            with self.subTest(share=share, blocked=bool(blocked)):
                layout, top = layout_with([((68, 20), wires(3)), ((69, 20), wires(4)), *blocked])
                old = {c.cell_index() for c in layout.each_cell()}
                cell = layout.create_cell("PDK_FILL")
                for pair in ((68, 99), (69, 99), (70, 99)):
                    cell.shapes(layout.layer(*pair)).insert(kdb.DBox(0, 0, share, share))
                top.insert(kdb.CellInstArray(cell.cell_index(), kdb.Trans(2000, 2000), kdb.Vector(10000, 0), kdb.Vector(0, 10000), 9, 9))
                lines = {line.split(":")[0]: line for line in script.run(layout, "sky130A", old)}
                self.assertEqual(["chipauto" in lines[n] for n in ("met1", "met2", "met3")], [own, own, False])
                self.assertFalse(cell.shapes(layout.layer(70, 99)).is_empty())       # other layers of that cell stay
                self.assertEqual(cell.shapes(layout.layer(68, 99)).is_empty(), own)

    def test_density_counts_both_sky130_fill_layers(self):
        process = density.PROCESSES["sky130A"]
        for pair in ((36, 28), (68, 99)):
            layout, top = layout_with([(pair, [(0, 0, 100, 40)])])
            self.assertAlmostEqual(density.measure(kdb, layout, top, process, "met1")[0][0].lowest, 0.4)


class AssessTest(unittest.TestCase):
    def assess(self, **changes):
        report = {"error": None, "problems": [], "summary": "5 fill shapes on 2 layers",
                  "density": {"status": "PASS", "message": "16 density rules met"}} | changes
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "a.gds"
            file.write_text("x")
            return [(c.id, c.status) for c in fill.assess(Evidence(Path(tmp), {"config": "0" * 64}), report, [file])]

    def test_statuses(self):
        S = CheckStatus
        self.assertEqual(self.assess(), [("fill", S.PASS), ("density", S.PASS)])
        self.assertEqual(self.assess(problems=["layer 8/0 changed"])[0], ("fill", S.FAIL))
        self.assertEqual(self.assess(error="cut off")[0], ("fill", S.NOT_RUN))
        self.assertEqual(self.assess(summary="0 fill shapes on 0 layers")[0], ("fill", S.NOT_RUN))
        self.assertEqual(self.assess(density={"status": "WARN", "message": "m"})[1], ("density", S.WARN))
        self.assertEqual(self.assess(density={"status": "NOT RUN", "message": "m"})[1], ("density", S.NOT_RUN))
        self.assertEqual([c.status for c in fill.assess(None, None, [])], [S.NOT_RUN, S.NOT_RUN])


if __name__ == "__main__":
    unittest.main()
