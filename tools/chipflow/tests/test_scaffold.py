"""chipflow init: starter projects, port classification, SCL pad assignment and (with Yosys) RTL import."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from chipflow.cli import main
from chipflow.config.pads import load_pad_map, validate_pads
from chipflow.config.project import load_project as load_scl_project
from chipflow.scaffold import Design, Port, ScaffoldError, classify, init_project, scl_pad_map
from chipflow.stages.design_model import load_design
from chipflow.targets.librelane.project import load_project as load_ll_project
from chipflow.targets.scl_c1d.profile import load_profile

YOSYS = os.environ.get("CHIPFLOW_TEST_YOSYS") or shutil.which("yosys")

PWM = """module pwm (input wire clk, input wire rst_n, input wire en, input wire [3:0] duty,
            output reg pwm_out, output reg done);
    reg [3:0] cnt;
    always @(posedge clk) begin
        if (!rst_n) begin cnt <= 0; pwm_out <= 0; done <= 0; end
        else if (en) begin cnt <= cnt + 1; pwm_out <= cnt < duty; done <= cnt == 4'hf; end
    end
endmodule
"""


class ClassifyTests(unittest.TestCase):
    def ports(self, *rows):
        return [Port(n, d, w) for n, d, w in rows]

    def test_clock_and_reset_by_name_and_polarity(self):
        d = classify("x", "x", self.ports(("clk", "input", 1), ("rst_n", "input", 1), ("a", "input", 3), ("y", "output", 2)),
                     None, None, None)
        self.assertEqual((d.clock, d.reset, d.reset_active), ("clk", "rst_n", "low"))
        self.assertEqual([p.name for p in d.inputs], ["rst_n", "a"])
        self.assertTrue(any("chosen by its name" in g for g in d.guesses))
        high = classify("x", "x", self.ports(("clock", "input", 1), ("reset", "input", 1), ("y", "output", 1)), None, None, None)
        self.assertEqual(high.reset_active, "high")

    def test_explicit_ports_and_errors(self):
        ports = self.ports(("tick", "input", 1), ("go", "input", 1), ("y", "output", 1))
        with self.assertRaisesRegex(ScaffoldError, "no clock port"):
            classify("x", "x", ports, None, None, None)
        d = classify("x", "x", ports, "tick", "go", "high")
        self.assertEqual(d.guesses, ("Reset go is declared synchronous; check the RTL.",))
        with self.assertRaisesRegex(ScaffoldError, "not an input"):
            classify("x", "x", ports, "y", "go", None)
        with self.assertRaisesRegex(ScaffoldError, "bidirectional"):
            classify("x", "x", self.ports(("clk", "input", 1), ("rst", "input", 1), ("io", "inout", 1)), None, None, None)
        with self.assertRaisesRegex(ScaffoldError, "one bit"):
            classify("x", "x", self.ports(("clk", "input", 2), ("rst", "input", 1), ("y", "output", 1)), None, None, None)


class SclPadTests(unittest.TestCase):
    def test_roles_take_their_preferred_qualified_cells(self):
        d = Design("p", "p", "clk", "rst_n", "low", (Port("rst_n", "input", 1), Port("d", "input", 4)),
                   (Port("y", "output", 6),), ())
        plan, unused = scl_pad_map(d, load_profile())
        by_port = {v[0]: (k, v[1], v[2]) for k, v in plan.items()}
        self.assertEqual(by_port["clk"][1], "IPAD30")
        self.assertEqual(by_port["rst_n"][1], "IPAD3D")
        self.assertTrue(all(by_port[f"d[{i}]"][1] == "IPAD2D" for i in range(4)))
        self.assertTrue(all(by_port[f"y[{i}]"][1:] == ("OPAD04", "INVR04") for i in range(6)))
        self.assertEqual(unused, [])

    def test_too_many_ports_names_the_frame_capacity(self):
        d = Design("p", "p", "clk", "rst", "high", (Port("rst", "input", 1), Port("d", "input", 8)), (Port("y", "output", 1),), ())
        with self.assertRaisesRegex(ScaffoldError, "6 input and 6 output slots"):
            scl_pad_map(d, load_profile())


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_librelane_starter_loads(self):
        files = init_project(self.tmp / "blinky", "librelane")
        project = load_ll_project(self.tmp / "blinky/chip.toml")
        self.assertEqual((project.name, project.top, project.clock.port), ("blinky", "blinky", "clk"))
        self.assertEqual(project.floorplan.die_um, (120.0, 120.0))
        self.assertEqual(project.rtl_tests[0].expected_passes, 4)
        self.assertIn(self.tmp / "blinky/.gitignore", files)
        with self.assertRaisesRegex(ScaffoldError, "not empty"):
            init_project(self.tmp / "blinky", "librelane")

    def test_scl_starter_loads_and_its_pads_validate(self):
        init_project(self.tmp / "starter", "scl_c1d", period_ns=80)
        project = load_scl_project(self.tmp / "starter/chip.toml")
        self.assertEqual(project.clock.period_ns, 80.0)
        rows = validate_pads(load_pad_map(self.tmp / "starter/pads.toml"), load_profile())
        self.assertEqual([r.id for r in rows if r.status.value == "FAIL"], [])

    def test_bad_name_and_target(self):
        with self.assertRaisesRegex(ScaffoldError, "project name"):
            init_project(self.tmp / "Bad Name", "librelane")
        with self.assertRaisesRegex(ScaffoldError, "--target"):
            init_project(self.tmp / "x", "sky130")

    def test_cli_init(self):
        self.assertEqual(main(["init", str(self.tmp / "c"), "--target", "librelane"]), 0)
        self.assertEqual(main(["init", str(self.tmp / "c"), "--target", "librelane"]), 2)


@unittest.skipUnless(YOSYS, "Yosys not found (set CHIPFLOW_TEST_YOSYS)")
class RtlImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rtl = self.tmp / "pwm.v"
        self.rtl.write_text(PWM)

    def test_librelane_import_constrains_every_port_and_writes_a_starter_test(self):
        init_project(self.tmp / "pwm", "librelane", top="pwm", rtl=[self.rtl], yosys=YOSYS, period_ns=10)
        project = load_ll_project(self.tmp / "pwm/chip.toml")
        self.assertEqual({p.port: p.width for p in project.inputs}, {"rst_n": 1, "en": 1, "duty": 4})
        self.assertEqual({p.port for p in project.outputs}, {"pwm_out", "done"})
        self.assertEqual((project.inputs[0].min_ns, project.inputs[0].max_ns), (0.5, 2.0))
        self.assertEqual(project.floorplan.core_utilization_pct, 40.0)
        self.assertEqual(project.rtl_tests[0].expected_passes, 2)
        self.assertTrue(any("placeholder" in m for m in project.manual_items))

    def test_starter_testbench_runs_on_the_rtl(self):
        iverilog = shutil.which("iverilog")
        if not iverilog:
            self.skipTest("iverilog not found")
        init_project(self.tmp / "pwm", "librelane", top="pwm", rtl=[self.rtl], yosys=YOSYS)
        out = self.tmp / "sim.vvp"
        subprocess.run([iverilog, "-g2012", "-o", str(out), str(self.tmp / "pwm/tb/pwm_tb.v"), str(self.tmp / "pwm/rtl/pwm.v")], check=True)
        text = subprocess.run([shutil.which("vvp"), str(out)], capture_output=True, text=True, check=True).stdout
        self.assertEqual(text.count("PASS:"), 2, text)

    def test_scl_import_pads_validate_against_the_elaborated_design(self):
        # The frame has six input slots: clock, reset and four more, so this variant has no enable.
        self.rtl.write_text(PWM.replace("input wire en, ", "").replace("else if (en)", "else"))
        init_project(self.tmp / "pwm", "scl_c1d", top="pwm", rtl=[self.rtl], yosys=YOSYS)
        load_scl_project(self.tmp / "pwm/chip.toml")
        out = self.tmp / "d.json"
        subprocess.run([YOSYS, "-q", "-p", f"read_verilog -sv {self.rtl}; hierarchy -top pwm; proc; write_json {out}"], check=True)
        rows = validate_pads(load_pad_map(self.tmp / "pwm/pads.toml"), load_profile(), load_design(json.loads(out.read_text()), "pwm"))
        self.assertEqual([(r.id, r.message) for r in rows if r.status.value == "FAIL"], [])

    def test_unknown_top(self):
        with self.assertRaisesRegex(ScaffoldError, "Yosys could not read"):
            init_project(self.tmp / "x", "librelane", top="nope", rtl=[self.rtl], yosys=YOSYS)


if __name__ == "__main__":
    unittest.main()
