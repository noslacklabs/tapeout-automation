import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
from pathlib import Path
import tempfile
import unittest

from chipauto.targets.scl_c1d.stages.def_model import DefError, read_def


DEF = """VERSION 5.8 ;
DESIGN demo ;
UNITS DISTANCE MICRONS 1000 ;
COMPONENTS 1 ;
- u0 INV + SOURCE TIMING + PLACED ( 0 0 ) N ;
END COMPONENTS
PINS 1 ;
- a + NET a + DIRECTION INPUT + USE SIGNAL + PORT
  + LAYER metal1 ( -1000 -1000 ) ( 1000 1000 ) + FIXED ( 0 0 ) N ;
END PINS
NETS 1 ;
- a ( PIN a ) ( u0 A ) + USE SIGNAL
  + ROUTED metal1 ( 0 0 ) ( 10000 * ) VIA12
  NEW metal2 ( 10000 0 ) ( * 10000 ) ;
END NETS
END DESIGN
"""


class DefModelTests(unittest.TestCase):
    def parse(self, text):
        with tempfile.TemporaryDirectory(prefix="def-") as directory:
            path = Path(directory) / "r.def"
            path.write_text(text, encoding="utf-8")
            return read_def(path, require_pins=True)

    def test_complete_counts_coordinates_and_vias(self):
        model = self.parse(DEF)
        self.assertEqual((len(model.components), len(model.pins), len(model.nets)), (1, 1, 1))
        self.assertEqual(model.wires[0].box, (-900, -900, 10900, 900))
        self.assertEqual(model.wires[1].box, (9000, -1000, 11000, 11000))
        self.assertEqual((model.vias[0].x, model.vias[0].y), (10000, 0))

    def test_net_requires_a_connection(self):
        with self.assertRaisesRegex(DefError, "connection"):
            self.parse(DEF.replace("NETS 1 ;", "NETS 2 ;\n- unused ;"))

    def test_rejects_declared_inventory_mismatches(self):
        for section in ("COMPONENTS", "PINS", "NETS"):
            with self.subTest(section=section), self.assertRaises(DefError):
                self.parse(DEF.replace(f"{section} 1 ;", f"{section} 2 ;"))

    def test_rejects_unplaced_component_and_unsupported_orientation(self):
        for placement in ("UNPLACED", "PLACED ( 0 0 ) S", "PLACED ( 0 0 ) INVALID"):
            with self.subTest(placement=placement), self.assertRaisesRegex(DefError, "component"):
                self.parse(DEF.replace("PLACED ( 0 0 ) N", placement, 1))

    def test_rejects_wrong_units_and_off_grid_geometry(self):
        for old, new in (("MICRONS 1000", "MICRONS 2000"), ("10000", "10001")):
            with self.subTest(new=new), self.assertRaises(DefError):
                self.parse(DEF.replace(old, new))

    def test_rejects_unknown_via_route_and_pin_records(self):
        for old, new in (("VIA12", "BADVIA"), ("metal1 ( 0 0 )", "metal3 ( 0 0 )"),
                         ("+ FIXED", "+ UNPLACED"), ("+ USE SIGNAL", "+ UNKNOWN SIGNAL")):
            with self.subTest(new=new), self.assertRaises(DefError):
                self.parse(DEF.replace(old, new))

    def test_rejects_missing_records_duplicate_connections_and_diagonals(self):
        for text in (
            DEF.replace("( u0 A )", "( missing A )"),
            DEF.replace("( u0 A )", "( u0 A ) ( u0 A )"),
            DEF.replace("( 10000 * )", "( 10000 10000 )"),
            DEF.replace("VIA12", "VIA12 MASK 1"),
            DEF.replace("END NETS", "END WRONG"),
        ):
            with self.subTest(text=text), self.assertRaises(DefError):
                self.parse(text)

    def test_rejects_unsupported_sections_and_truncated_records(self):
        for text in (DEF.replace("END DESIGN", "SPECIALNETS 0 ;\nEND SPECIALNETS\nEND DESIGN"),
                     DEF.replace("( 10000 * ) VIA12", "( 10000 * VIA12")):
            with self.assertRaises(DefError):
                self.parse(text)

    def test_accepts_negative_track_offset_and_reset_tieoff_nets(self):
        text = (
            "VERSION 5.8 ;\nDESIGN demo ;\nUNITS DISTANCE MICRONS 1000 ;\n"
            "TRACKS X -500 DO 20 STEP 2000 LAYER metal1 ;\n"
            "COMPONENTS 2 ;\n"
            "- u0 INV + PLACED ( 0 0 ) N ;\n"
            "- u1 TIEH + PLACED ( 2000 0 ) N ;\n"
            "END COMPONENTS\n"
            "PINS 1 ;\n"
            "- rst + NET rst + DIRECTION INPUT + USE SIGNAL + PORT\n"
            "  + LAYER metal1 ( -1000 -1000 ) ( 1000 1000 ) + FIXED ( 0 0 ) N ;\n"
            "END PINS\n"
            "NETS 2 ;\n"
            "- rst ( PIN rst ) ( u0 A ) + USE RESET ;\n"
            "- hi ( u1 Y ) ( u0 B ) + USE TIEOFF ;\n"
            "END NETS\nEND DESIGN\n"
        )
        model = self.parse(text)
        self.assertEqual(len(model.nets), 2)

    def test_keeps_power_ground_and_flipped_orientations_rejected(self):
        for bad in (
            DEF.replace("+ USE SIGNAL", "+ USE POWER"),
            DEF.replace("+ USE SIGNAL", "+ USE GROUND"),
            DEF.replace("END COMPONENTS", "END COMPONENTS").replace("PLACED ( 0 0 ) N", "PLACED ( 0 0 ) FS", 1),
            DEF.replace("UNITS DISTANCE MICRONS 1000 ;", "UNITS DISTANCE MICRONS 1000 ;\nROW R1 CORE 0 10000 FS DO 10 BY 1 STEP 1000 0 ;"),
        ):
            with self.subTest(bad=bad), self.assertRaises(DefError):
                self.parse(bad)
