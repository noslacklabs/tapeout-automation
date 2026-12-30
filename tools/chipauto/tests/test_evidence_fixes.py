"""Regression tests for SPEF rescaling, netlist copies and the CDL of unused pads."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
from pathlib import Path
import shutil
import tempfile
import types
import unittest

from chipauto.signoff import estimate, sim
from chipauto.targets.scl_c1d.stages.cdl import CdlError, generate_cdl
from chipauto.targets.scl_c1d.stages.def_model import Component, Net, Pin, RoutedDef
from chipauto.stages.library_model import CdlSubckt


class EstimateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_rescale_spef_ignores_ports_section_when_reading_name_map(self):
        spef = self.tmp / "in.spef"
        out = self.tmp / "out.spef"
        spef.write_text(
            "*SPEF \"IEEE 1481-1999\"\n"
            "*DESIGN \"demo\"\n"
            "*T_UNIT 1 NS\n"
            "*C_UNIT 1 PF\n"
            "*R_UNIT 1 OHM\n"
            "*L_UNIT 1 HENRY\n"
            "*NAME_MAP\n"
            "*1 sig\\[0\\]\n"
            "*PORTS\n"
            "*1 I\n"
            "*D_NET *1 2.0\n"
            "*CONN\n"
            "*P *1 I\n"
            "*CAP\n"
            "1 *1 2.0\n"
            "*END\n",
            encoding="utf-8",
        )
        changed = estimate.rescale_spef(spef, out, {"sig[0]": 6.0})
        self.assertEqual(changed, 1)
        text = out.read_text(encoding="utf-8")
        self.assertIn("*D_NET *1 6", text)
        self.assertIn("1 *1 6", text)

    def test_rescale_spef_does_not_zero_net_or_crash_on_cap_comment(self):
        spef = self.tmp / "in.spef"
        out = self.tmp / "out.spef"
        spef.write_text(
            "*SPEF \"IEEE 1481-1999\"\n"
            "*DESIGN \"demo\"\n"
            "*T_UNIT 1 NS\n"
            "*C_UNIT 1 PF\n"
            "*R_UNIT 1 OHM\n"
            "*L_UNIT 1 HENRY\n"
            "*D_NET a 2.0\n"
            "*CAP\n"
            "// ground cap\n"
            "1 a:1 2.0\n"
            "*END\n"
            "*D_NET b 3.0\n"
            "*CAP\n"
            "1 b:1 3.0\n"
            "*END\n",
            encoding="utf-8",
        )
        # Net a has a 0.0 estimate (e.g., square/via-only wire box); net b scales normally.
        changed = estimate.rescale_spef(spef, out, {"a": 0.0, "b": 6.0})
        self.assertEqual(changed, 1)
        text = out.read_text(encoding="utf-8")
        self.assertIn("*D_NET a 2", text)
        self.assertIn("1 a:1 2", text)
        self.assertIn("*D_NET b 6", text)
        self.assertIn("1 b:1 6", text)

    def test_rescale_spef_rejects_bad_c_unit(self):
        spef = self.tmp / "in.spef"
        out = self.tmp / "out.spef"
        spef.write_text(
            "*SPEF \"IEEE 1481-1999\"\n"
            "*DESIGN \"demo\"\n"
            "*T_UNIT 1 NS\n"
            "*C_UNIT 0 PF\n"
            "*R_UNIT 1 OHM\n"
            "*L_UNIT 1 HENRY\n"
            "*D_NET a 2.0\n"
            "*END\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            estimate.rescale_spef(spef, out, {"a": 4.0})

    def test_lef_wire_capacitance_rejects_zero_unit(self):
        lef = self.tmp / "tech.lef"
        lef.write_text(
            "UNITS\n  CAPACITANCE PICOFARADS 0 ;\nEND UNITS\n"
            "LAYER m1\n  TYPE ROUTING ;\n  CAPACITANCE CPERSQDIST 1 ;\n  EDGECAPACITANCE 1 ;\nEND m1\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            estimate.lef_wire_capacitance(lef)


class IcarusNetlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def _copy(self, verilog: str) -> tuple[dict, str]:
        src = self.tmp / "routed.v"
        dst = self.tmp / "routed-sim.v"
        src.write_text(verilog, encoding="utf-8")
        record = sim.icarus_netlist(src, dst)
        return record, dst.read_text(encoding="utf-8")

    def test_multi_port_and_ansi_ports_are_not_split(self):
        record, text = self._copy(
            "module t(input [1:0] a, output [1:0] b);\n"
            " input [1:0] c, d;\n"
            " wire [1:0] a;\n"
            " wire [1:0] c;\n"
            " wire [1:0] internal;\n"
            " INV u1 (.A(a[0]), .Y(internal[0]));\n"
            " INV u2 (.A(c[1]), .Y(internal[1]));\n"
            " assign b = internal;\n"
            "endmodule\n"
        )
        self.assertEqual(record["vectors_split"], 0)
        self.assertIn(" wire [1:0] a;", text)
        self.assertIn(" wire [1:0] c;", text)
        self.assertIn(" wire [1:0] internal;", text)

    def test_part_select_semicolon_and_out_of_range_leave_vector_alone(self):
        record, text = self._copy(
            "module t;\n"
            " wire [1:0] part;\n"
            " wire [1:0] whole_semi;\n"
            " wire [1:0] bad_idx;\n"
            " wire [2:0] ok;\n"
            " assign x = part[1:0];\n"
            " assign y = whole_semi;\n"
            " INV u1 (.A(bad_idx[0]), .Y(bad_idx[5]));\n"
            " INV u2 (.A(ok[0]), .Y(ok[2]));\n"
            "endmodule\n"
        )
        self.assertEqual(record["vectors_split"], 1)
        self.assertIn(" wire [1:0] part;", text)
        self.assertIn(" wire [1:0] whole_semi;", text)
        self.assertIn(" wire [1:0] bad_idx;", text)
        self.assertIn(" wire \\ok[0] ;", text)
        self.assertIn(" wire \\ok[2] ;", text)

    def test_duplicate_wire_declaration_across_modules_is_left_alone(self):
        record, text = self._copy(
            "module a;\n wire [1:0] w;\n INV u (.A(w[0]), .Y(w[1]));\nendmodule\n"
            "module b;\n wire [1:0] w;\n INV u (.A(w[0]), .Y(w[1]));\nendmodule\n"
        )
        self.assertEqual(record["vectors_split"], 0)
        self.assertEqual(text.count(" wire [1:0] w;"), 2)

    def test_escaped_vector_with_whole_use_and_plain_collision(self):
        record, text = self._copy(
            "module t;\n"
            " wire [1:0] \\esc.bus ;\n"
            " INV u1 (.A(\\esc.bus [0]), .Y(y));\n"
            " BUS u2 (.A(\\esc.bus ));\n"
            " wire [1:0] dup;\n"
            " wire [1:0] \\dup ;\n"
            " INV u3 (.A(dup[0]), .Y(\\dup [1]));\n"
            "endmodule\n"
        )
        self.assertIn(" wire [1:0] \\esc.bus ;", text)
        self.assertLessEqual(record["vectors_split"], 1)
        self.assertNotIn("wire \\dup[0] ;\n wire \\dup[1] ;\n wire \\dup[0] ;", text)


class UnusedPadCdlTests(unittest.TestCase):
    def setUp(self):
        self.core = {"INV": CdlSubckt("INV", ("A", "Y", "VDD", "VSS"), "")}
        self.io = {
            "OPAD": CdlSubckt("OPAD", ("PAD", "A", "VSS", "VDD"), ""),
            "VDDPAD": CdlSubckt("VDDPAD", ("VDD", "VSS"), ""),
            "IPAD": CdlSubckt("IPAD", ("PAD", "Y", "VDD", "VSS"), ""),
            "SPARE_NON_IN1": CdlSubckt("SPARE_NON_IN1", ("VSS", "IOPIN", "OUT1", "VDD"), ""),
        }
        self.data = {"modules": {"demo": {
            "ports": {"a": {"direction": "input", "bits": [2]},
                      "y": {"direction": "output", "bits": [3]}},
            "cells": {"u0": {"type": "INV", "port_directions": {"A": "input", "Y": "output"},
                             "connections": {"A": [2], "Y": [3]}}},
        }}}
        self.routed = RoutedDef("demo", (Component("u0", "INV", 0, 0),),
            (Pin("a", "a", "input", "metal1", (0, 0, 5, 5)),
             Pin("y", "y", "output", "metal1", (0, 0, 5, 5))),
            (Net("a", (("PIN", "a"), ("u0", "A"))),
             Net("y", (("PIN", "y"), ("u0", "Y")))), (), ())
        self.pads = [{"pad": 1, "cell": "IPAD", "core_port": "a"},
                     {"pad": 2, "cell": "OPAD", "core_port": "y"}]
        self.models = {"IPAD": {"pad_pin": "PAD", "core_pin": "Y"},
                       "OPAD": {"pad_pin": "PAD", "core_pin": "A"}}

    def test_unused_pad_without_in1_uses_pad_models_or_errors(self):
        # Without a pad_models entry or an IN1 pin, PAD8 would be left unconnected.
        with self.assertRaises(CdlError):
            generate_cdl(self.data, self.routed, "CHIP", self.pads, [{"slot": 13, "cell": "VDDPAD"}],
                         self.core, self.io, self.models, [{"slot": 8, "cell": "SPARE_NON_IN1"}])

        models = {**self.models, "SPARE_NON_IN1": {"pad_pin": "IOPIN", "core_pin": "OUT1"}}
        text, _ = generate_cdl(self.data, self.routed, "CHIP", self.pads, [{"slot": 13, "cell": "VDDPAD"}],
                               self.core, self.io, models, [{"slot": 8, "cell": "SPARE_NON_IN1"}])
        self.assertIn("XUNUSED8 VSS PAD8 open_8_OUT1 VDD SPARE_NON_IN1", text)

    def test_unused_pad_rejects_duplicate_or_colliding_slots(self):
        self.io["SPARE"] = CdlSubckt("SPARE", ("VSS", "IN1", "OUT1", "VDD"), "")
        for bad in ([{"slot": 1, "cell": "SPARE"}], [{"slot": 8, "cell": "SPARE"}, {"slot": 8, "cell": "SPARE"}]):
            with self.subTest(bad=bad), self.assertRaises(CdlError):
                generate_cdl(self.data, self.routed, "CHIP", self.pads, [{"slot": 13, "cell": "VDDPAD"}],
                             self.core, self.io, self.models, bad)


if __name__ == "__main__":
    unittest.main()
