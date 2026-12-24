"""Shared simulation checks (chipflow.signoff.sim) and the SCL simulation stages.

Tests that compile Verilog need Icarus: set CHIPFLOW_TEST_IVERILOG_BIN to the
directory holding iverilog and vvp. Without it they skip with that reason.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
import os
from pathlib import Path
import shutil
import tempfile
import types
import unittest

from chipflow.runner.execution import run_command
from chipflow.signoff import sim
from chipflow.signoff.evidence import Evidence
from chipflow.targets.scl_c1d.profile import load_profile
from chipflow.targets.scl_c1d.stages.simulation import pad_shell, rtl_tests_stage

REPO = Path(__file__).resolve().parents[3]
ICARUS = os.environ.get("CHIPFLOW_TEST_IVERILOG_BIN")
S8_PADS = [
    {"port": "clk", "core_port": "clk", "dir": "in", "cell": "IPAD30"},
    {"port": "rst", "core_port": "rst", "dir": "in", "cell": "IPAD2D"},
    {"port": "miso", "core_port": "miso", "dir": "in", "cell": "IPAD2D"},
    *({"port": f"gpi[{i}]", "core_port": f"gpi[{i}]", "dir": "in", "cell": "IPAD2D"} for i in range(3)),
    {"port": "sck", "core_port": "sck_b", "dir": "out", "cell": "OPAD04"},
    {"port": "cs_n", "core_port": "cs_n_b", "dir": "out", "cell": "OPAD04"},
    {"port": "mosi", "core_port": "mosi_b", "dir": "out", "cell": "OPAD04"},
    *({"port": f"gpo[{i}]", "core_port": f"gpo_b[{i}]", "dir": "out", "cell": "OPAD04"} for i in range(3)),
]


def case(label, passes=4, fails=0, probe=(5, 0), error=None, sdf_kind=None, sdf_errors=(), log=None):
    out = {"label": label, "passes": passes, "fails": fails, "probe": probe, "sdf_kind": sdf_kind,
           "sdf_errors": list(sdf_errors), "sdf_unmatched": [], "sdf_timingchecks_ignored": 0, "log": log}
    if error:
        out["error"] = error
    return out


class SimUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "sim.log"
        self.log.write_text("PASS: a\n")
        self.ev = Evidence(self.tmp, {"x": "0" * 64})

    def test_helper_annotates_scope_and_probes_outputs(self):
        text = sim.helper_module("tb.dut", sim.SdfRun("max", Path("/r/chip.sdf")), "clk", ("q", "y"), sdf_scope="tb.dut.core")
        self.assertIn('$sdf_annotate("/r/chip.sdf", tb.dut.core);', text)
        self.assertIn("always @(tb.dut.q or tb.dut.y)", text)
        self.assertIn("always @(posedge tb.dut.clk)", text)
        self.assertNotIn("sdf_annotate", sim.helper_module("tb.dut", None, "clk", ("q",)))
        for bad in (("dut", None, "clk", ("q",)), ("tb.dut", None, "clk", ("q[0]",)), ("tb.dut", None, "clk", ())):
            with self.assertRaises(ValueError):
                sim.helper_module(*bad)

    def test_cell_model_copy_removes_only_edge_ifnone(self):
        src = self.tmp / "cells.v"
        src.write_text("ifnone (A => Y) = 0;\n\t\tifnone (posedge CLK => (Q+:D)) = 0;\n  ifnone (negedge R => (Q+:1'b0)) = 0;\n")
        record = sim.icarus_cell_models(src, self.tmp / "copy.v")
        self.assertEqual(record["removed_edge_ifnone_paths"], 2)
        self.assertIn("ifnone (A => Y)", (self.tmp / "copy.v").read_text())
        self.assertNotIn("posedge", (self.tmp / "copy.v").read_text())

    def test_tests_need_every_case_in_every_run(self):
        ok = sim.assess_tests(self.ev, "routed_tests", [case("a", log=self.log), case("b", log=self.log)], 4)
        self.assertEqual(ok.status.value, "PASS")
        self.assertEqual(sim.assess_tests(self.ev, "routed_tests", [case("a", passes=3, log=self.log)], 4).status.value, "FAIL")
        self.assertEqual(sim.assess_tests(self.ev, "routed_tests", [case("a", fails=1, log=self.log)], 4).status.value, "FAIL")
        self.assertEqual(sim.assess_tests(self.ev, "routed_tests", [case("a", error="compile exit 1")], 4).status.value, "NOT RUN")

    def test_probe_rules(self):
        plain = case("nodelay", log=self.log)
        timed = [case("sdf-max", probe=(5, 400), sdf_kind="max", log=self.log)]
        self.assertEqual(sim.assess_probe(self.ev, plain, timed).status.value, "PASS")
        self.assertEqual(sim.assess_probe(self.ev, plain, [case("sdf-max", probe=(5, 0), sdf_kind="max", log=self.log)]).status.value, "FAIL")
        self.assertEqual(sim.assess_probe(self.ev, plain, [case("sdf-max", probe=(5, 400), sdf_kind="max",
                                                                   sdf_errors=["SDF ERROR: x"], log=self.log)]).status.value, "FAIL")
        self.assertEqual(sim.assess_probe(self.ev, case("nodelay", probe=(0, 0), log=self.log), timed).status.value, "NOT RUN")
        self.assertEqual(sim.assess_probe(self.ev, case("nodelay", probe=(5, 30), log=self.log), timed).status.value, "NOT RUN")
        self.assertEqual(sim.assess_probe(self.ev, case("nodelay", probe=None, log=self.log), timed).status.value, "NOT RUN")

    def test_pad_shell_follows_profile_polarity_and_buses(self):
        text = pad_shell("s8", "s8_core", S8_PADS, load_profile())
        self.assertIn("module s8(clk, rst, miso, gpi, sck, cs_n, mosi, gpo);", text)
        self.assertIn("input [2:0] gpi;", text)
        self.assertIn("output [2:0] gpo;", text)
        self.assertIn("assign gpo[2] = ~core_gpo_b[2];", text)
        self.assertIn("assign core_rst = rst;", text)
        self.assertIn("s8_core core(.clk(core_clk), .rst(core_rst), .miso(core_miso), .gpi(core_gpi), .sck_b(core_sck_b)", text)
        with self.assertRaises(ValueError):
            pad_shell("s8", "s8_core", [{"port": "x", "core_port": "x", "dir": "in", "cell": "NOPE"}], load_profile())


@unittest.skipUnless(ICARUS, "set CHIPFLOW_TEST_IVERILOG_BIN to run Icarus-backed tests")
class IcarusTests(unittest.TestCase):
    def tool(self, name):
        return types.SimpleNamespace(executable=Path(ICARUS) / name, sha256=__import__("chipflow.runner.execution", fromlist=["x"]).sha256_file(Path(ICARUS) / name))

    @unittest.skipUnless((REPO / "projects/s8/rtl/s8.v").is_file(), "the S8 RTL is private and not in the repository")
    def test_s8_smoke_test_passes_on_the_rtl_through_the_scl_stage(self):
        from chipflow.cli import snapshot_project
        from chipflow.config import load_project
        project = load_project(REPO / "projects" / "s8" / "chip.toml")
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "resolved-project.json").write_text("{}")
            snapshot_project(project, run)
            toolchain = types.SimpleNamespace(tool=self.tool)
            spec = rtl_tests_stage(project, load_profile(), toolchain, run)
            stage = run / "stages" / "rtl_tests"
            stage.mkdir(parents=True)
            spec.prepare(stage)
            # The stage runs ``python -I`` against the installed package; here the source tree stands in.
            command = [c for c in spec.command if c != "-I"]
            result = run_command(command, stage, 600, {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                       "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
            self.assertTrue(result.succeeded, Path(result.stderr_log).read_text())
            assessment = spec.assess(stage, result, ())
            self.assertEqual(assessment.checks[0].status.value, "PASS", assessment.checks[0].message)

    def test_pad_shell_compiles_around_a_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shell.v").write_text(pad_shell("s8", "s8_core", S8_PADS, load_profile()))
            (root / "core.v").write_text("module s8_core(input clk, input rst, input miso, input [2:0] gpi, output sck_b, "
                                         "output cs_n_b, output mosi_b, output [2:0] gpo_b); assign gpo_b = ~gpi; "
                                         "assign {sck_b, cs_n_b, mosi_b} = 3'b000; endmodule\n")
            result = run_command([str(Path(ICARUS) / "iverilog"), "-o", "x.vvp", "-s", "s8", "shell.v", "core.v"], root, 60)
            self.assertTrue(result.succeeded, Path(result.stderr_log).read_text())



class IcarusSdfTests(unittest.TestCase):
    def test_bare_conditions_are_parenthesized(self):
        # Found by the dataset seed runs: OpenSTA's COND without parentheses stopped Icarus annotating.
        from chipflow.signoff.sim import icarus_sdf
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "a.sdf", Path(tmp) / "b.sdf"
            src.write_text("    (COND B1 == 1'b0\n     (IOPATH A1 X (0.1::0.2) (0.1::0.2)))\n"
                           "    (COND A1 == 1'b0 & A2 == 1'b1\n     (IOPATH B1 X (1::1) (1::1)))\n"
                           "    (COND (A1 == 1'b0 && A2 == 1'b1)\n     (IOPATH B1 Y (1::1) (1::1)))\n")
            record = icarus_sdf(src, dst)
            text = dst.read_text()
            self.assertEqual(record["conditions_rewritten"], 2)
            self.assertIn("(COND (B1 == 1'b0)\n", text)
            self.assertIn("(COND (A1 == 1'b0 && A2 == 1'b1)\n     (IOPATH B1 X", text)
            self.assertEqual(text.count("IOPATH"), 3)


if __name__ == "__main__":
    unittest.main()
