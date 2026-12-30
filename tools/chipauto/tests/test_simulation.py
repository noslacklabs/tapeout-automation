"""Shared simulation checks (chipauto.signoff.sim) and the SCL simulation stages.

Tests that compile Verilog need Icarus: set CHIPAUTO_TEST_IVERILOG_BIN to the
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
from unittest.mock import patch

from chipauto.runner.execution import run_command
from chipauto.signoff import sim, simrun
from chipauto.signoff.evidence import Evidence
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages.simulation import pad_shell, rtl_tests_stage

REPO = Path(__file__).resolve().parents[3]
ICARUS = os.environ.get("CHIPAUTO_TEST_IVERILOG_BIN")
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
        src.write_text("specify\nif (E) (posedge CLK => (Q+:D)) = 0;\nif (E) (R => Q) = 0;\nifnone (A => Y) = 0;\n"
                       "\t\tifnone (posedge CLK => (Q+:D)) = 0;\n  ifnone (negedge R => (Q+:1'b0)) = 0;\nendspecify\n")
        record = sim.icarus_cell_models(src, self.tmp / "copy.v")
        self.assertEqual((record["removed_edge_ifnone_paths"], record["unconditional_edge_paths"]), (2, 0))
        self.assertIn("ifnone (A => Y)", (self.tmp / "copy.v").read_text())
        self.assertEqual((self.tmp / "copy.v").read_text().count("posedge"), 1)

    def test_edge_ifnone_that_is_the_only_path_between_its_pins_is_kept(self):
        # GF180MCU's XOR: nothing competes with the default path, and without it no SDF delay could be applied.
        src = self.tmp / "cells.v"
        src.write_text("module x(A, Z);\nspecify\n ifnone\n // (A => Z) posedge\n (posedge A => (Z:A)) = (1.0,1.0);\n"
                       " ifnone (negedge A => (Z:A)) = (1.0,1.0);\nendspecify\nendmodule\n"
                       "module y(A, Z);\nspecify\n if (B) (A => Z) = 1;\n ifnone (posedge A => (Z:A)) = 1;\nendspecify\nendmodule\n")
        record = sim.icarus_cell_models(src, self.tmp / "copy.v")
        text = (self.tmp / "copy.v").read_text()
        self.assertEqual((record["removed_edge_ifnone_paths"], record["unconditional_edge_paths"]), (1, 2))
        self.assertNotIn("ifnone", text)
        self.assertIn("(negedge A => (Z:A)) = (1.0,1.0);", text)
        self.assertEqual(text.count("posedge A"), 1)

    def test_models_without_a_timescale_get_one(self):
        src = self.tmp / "cells.v"
        for text, added in (("module a; endmodule\n", True), ("`timescale 1ns / 10ps\nmodule a; endmodule\n", False)):
            src.write_text(text)
            record = sim.icarus_cell_models(src, self.tmp / "copy.v")
            self.assertEqual(record["timescale_added"], added)
            self.assertEqual((self.tmp / "copy.v").read_text(), ("`timescale 1ns/1ps\n" if added else "") + text)

    def test_repeated_sdf_paths_take_the_outer_delays(self):
        src, dst = self.tmp / "chip.sdf", self.tmp / "copy.sdf"
        cell = """ (CELL (CELLTYPE "xor2") (INSTANCE {0}) (DELAY (ABSOLUTE
    (IOPATH A Z (0.25:0.26:0.27) (0.29::0.30))
    (IOPATH A Z (0.15::0.16) (0.08::0.31))
    (COND B (IOPATH A Z (0.9::0.9) (0.9::0.9)))
    (IOPATH B Z (0.5::0.5) (0.6::0.6)))))\n"""
        src.write_text("(DELAYFILE\n" + cell.format("u1") + cell.format("u2") + ")\n")
        record = sim.icarus_sdf(src, dst)
        text = dst.read_text()
        self.assertEqual(record["repeated_paths_merged"], 2)
        self.assertEqual(text.count("(IOPATH A Z (0.15:0.26:0.27) (0.08::0.31))"), 4)
        self.assertEqual(text.count("(IOPATH A Z (0.9::0.9) (0.9::0.9))"), 2)
        self.assertEqual(text.count("(IOPATH B Z (0.5::0.5) (0.6::0.6))"), 2)

    def test_netlist_copy_splits_internal_vectors_only(self):
        src = self.tmp / "routed.v"
        src.write_text("module t (q);\n output [1:0] q;\n wire [1:0] q;\n wire [4:0] \\u.ir ;\n wire [0:0] _9_;\n wire [1:0] whole;\n"
                       " INV a (.A(\\u.ir [4]), .Y(q[0]));\n INV b (.A(_9_[0]), .Y(\\u.ir [4]));\n BUS c (.A(whole));\nendmodule\n")
        record = sim.icarus_netlist(src, self.tmp / "copy.v")
        text = (self.tmp / "copy.v").read_text()
        self.assertEqual(record["vectors_split"], 2)
        self.assertIn(".A(\\u.ir[4] )", text)
        self.assertIn(".A(\\_9_[0] )", text)
        self.assertIn(".Y(q[0])", text)
        self.assertIn(" wire [1:0] whole;", text)

    def test_probe_fails_when_an_sdf_run_never_changes(self):
        plain = case("plain", probe=(5, 0), log=self.log)
        good = case("max", probe=(5, 900), sdf_kind="max", log=self.log)
        still = case("min", probe=(0, 2147483647), sdf_kind="min", log=self.log)
        self.assertEqual(sim.assess_probe(self.ev, plain, [good]).status.value, "PASS")
        self.assertEqual(sim.assess_probe(self.ev, plain, [good, still]).status.value, "FAIL")

    def test_simrun_reports_the_sdf_kind(self):
        # Without it the SCL stage cannot tell timed runs from the plain one, and the probe never runs.
        plan = {"iverilog": "x", "vvp": "x", "cases": [{"label": "a", "group": "g", "expected": 1, "files": [], "tops": [], "sdf_kind": "max"}]}
        (self.tmp / "plan.json").write_text(json.dumps(plan))
        old = os.getcwd()
        os.chdir(self.tmp)
        try:
            with patch("chipauto.signoff.simrun.run_case", return_value={"label": "a"}):
                simrun.main(["plan.json"])
        finally:
            os.chdir(old)
        self.assertEqual(json.loads((self.tmp / "sim-results.json").read_text())[0]["sdf_kind"], "max")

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


@unittest.skipUnless(ICARUS, "set CHIPAUTO_TEST_IVERILOG_BIN to run Icarus-backed tests")
class IcarusTests(unittest.TestCase):
    def tool(self, name):
        return types.SimpleNamespace(executable=Path(ICARUS) / name, sha256=__import__("chipauto.runner.execution", fromlist=["x"]).sha256_file(Path(ICARUS) / name))

    @unittest.skipUnless((REPO / "projects/s8/rtl/s8.v").is_file(), "the S8 RTL is private and not in the repository")
    def test_s8_smoke_test_passes_on_the_rtl_through_the_scl_stage(self):
        from chipauto.cli import snapshot_project
        from chipauto.config import load_project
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
        from chipauto.signoff.sim import icarus_sdf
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


class ParameterizedRtlTests(unittest.TestCase):
    def _make_project(self, root: Path, *, parameters: str = "{ WIDTH = 8 }", instance: str | None = "tb.dut"):
        from chipauto.config import load_project
        (root / "rtl").mkdir(parents=True, exist_ok=True)
        (root / "tb").mkdir(parents=True, exist_ok=True)
        (root / "rtl" / "dut.v").write_text(
            "module dut #(parameter WIDTH = 4) (input clk, input rst_n, input [WIDTH-1:0] d, output [WIDTH-1:0] q);\n"
            "  assign q = d;\nendmodule\n",
            encoding="utf-8",
        )
        (root / "tb" / "tb.v").write_text(
            "module tb; reg clk=0, rst_n=1; reg [7:0] d=0; wire [7:0] q; dut u(.clk(clk),.rst_n(rst_n),.d(d),.q(q)); endmodule\n",
            encoding="utf-8",
        )
        (root / "pads.toml").write_text("schema_version = 1\n", encoding="utf-8")
        inst_field = f', instance = "{instance}"' if instance else ""
        (root / "chip.toml").write_text(
            f"""schema_version = 1
[project]
name = "param-demo"
top = "dut"
sources = ["rtl/dut.v"]
parameters = {parameters}
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "OS0000"
mode = "development"
development_identifiers = true
[clock]
port = "clk"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 2.5
uncertainty_ns = 0.0
[reset]
port = "rst_n"
kind = "synchronous"
active = "low"
[io]
corners = ["min", "typ", "max"]
inputs = [{{ port = "rst_n", min_ns = 0.0, max_ns = 0.0 }}, {{ port = "d", min_ns = 0.0, max_ns = 0.0 }}]
outputs = [{{ port = "q", min_ns = 0.0, max_ns = 0.0, load_pf = 10.0 }}]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
rtl_tests = [{{ testbench = "tb/tb.v", expected_passes = 1{inst_field} }}]
""",
            encoding="utf-8",
        )
        return load_project(root / "chip.toml")

    def _prepare_run(self, project, run: Path):
        from chipauto.cli import snapshot_project
        from chipauto.runner.execution import atomic_write_json, sha256_file
        (run / "resolved-project.json").write_text("{}", encoding="utf-8")
        snapshot_project(project, run)
        elab_dir = run / "stages" / "elaboration"
        elab_dir.mkdir(parents=True)
        design_path = elab_dir / "design.json"
        design = {
            "schema_version": 1,
            "top": "dut",
            "ports": {
                "clk": {"direction": "input", "width": 1, "canonical_bits": ["clk"]},
                "rst_n": {"direction": "input", "width": 1, "canonical_bits": ["rst_n"]},
                "d": {"direction": "input", "width": 8, "canonical_bits": [f"d[{i}]" for i in range(8)]},
                "q": {"direction": "output", "width": 8, "canonical_bits": [f"q[{i}]" for i in range(8)]},
            },
        }
        design_path.write_text(json.dumps(design), encoding="utf-8")
        atomic_write_json(run / "execution.json", {
            "stages": [{
                "id": "elaboration",
                "status": "succeeded",
                "artifacts": [{"path": "stages/elaboration/design.json", "sha256": sha256_file(design_path)}],
            }],
            "cancelled": False,
            "complete": True,
        })

    def _fake_toolchain(self, root: Path):
        from chipauto.runner.execution import sha256_file
        fake = root / "tool.exe"
        fake.write_text("x", encoding="utf-8")
        digest = sha256_file(fake)
        return types.SimpleNamespace(tool=lambda name: types.SimpleNamespace(executable=fake, sha256=digest))

    def test_assess_tests_rejects_missing_or_mismatched_parameter_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "sim.log"
            ev = Evidence(root, {"plan": "0" * 64})
            po = {"parameters": {"WIDTH": 8}, "port_widths": {"d": 8, "q": 8}}
            log.write_text("PASS: ok\n", encoding="utf-8")
            self.assertEqual(sim.assess_tests(ev, "rtl_tests", [case("test0", passes=1, log=log)], 1,
                                              parameter_overrides=po).status.value, "NOT RUN")
            log.write_text(
                "CHIPAUTO_PARAM MISMATCH WIDTH\nCHIPAUTO_PARAM_PORT OK d\nCHIPAUTO_PARAM_PORT OK q\nPASS: ok\n",
                encoding="utf-8",
            )
            self.assertEqual(sim.assess_tests(ev, "rtl_tests", [case("test0", passes=1, log=log)], 1,
                                              parameter_overrides=po).status.value, "NOT RUN")
            log.write_text(
                "CHIPAUTO_PARAM OK WIDTH\nCHIPAUTO_PARAM_PORT OK d\nCHIPAUTO_PARAM_PORT OK q\nPASS: ok\n",
                encoding="utf-8",
            )
            self.assertEqual(sim.assess_tests(ev, "rtl_tests", [case("test0", passes=1, log=log)], 1,
                                              parameter_overrides=po).status.value, "PASS")

    def test_rtl_tests_stage_wraps_parameterized_design_and_checks_evidence(self):
        from chipauto.runner.execution import sha256_file
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir, run = root / "proj", root / "run"
            run.mkdir()
            project = self._make_project(proj_dir)
            self._prepare_run(project, run)
            spec = rtl_tests_stage(project, load_profile(), self._fake_toolchain(root), run)
            self.assertEqual(spec.dependencies, ("elaboration",))
            stage = run / "stages" / "rtl_tests"
            stage.mkdir(parents=True)
            spec.prepare(stage)

            orig_staged = stage / "work" / "src" / "0000_dut.v"
            self.assertIn("module dut #(parameter WIDTH = 4)", orig_staged.read_text(encoding="utf-8"))
            plan = json.loads((stage / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["parameter_overrides"]["parameters"], {"WIDTH": 8})
            self.assertEqual(plan["cases"][0]["tops"], ["tb"])
            self.assertTrue(plan["generated_sha256"])
            for rel, digest in plan["generated_sha256"].items():
                self.assertEqual(sha256_file(stage / rel), digest)

            log = stage / "sim.log"
            results = [{"label": "test0", "group": "test0", "expected": 1, "passes": 1, "fails": 0, "log": str(log)}]
            (stage / "sim-results.json").write_text(json.dumps(results), encoding="utf-8")
            log.write_text("PASS: ok\n", encoding="utf-8")
            self.assertEqual(spec.assess(stage, None, ()).checks[0].status.value, "NOT RUN")
            log.write_text(
                "CHIPAUTO_PARAM OK WIDTH\n"
                "CHIPAUTO_PARAM_PORT OK clk\nCHIPAUTO_PARAM_PORT OK rst_n\n"
                "CHIPAUTO_PARAM_PORT OK d\nCHIPAUTO_PARAM_PORT OK q\nPASS: ok\n",
                encoding="utf-8",
            )
            self.assertEqual(spec.assess(stage, None, ()).checks[0].status.value, "PASS")

            wrapper_rel = next(k for k in plan["generated_sha256"] if k.endswith("_wrapper.v"))
            (stage / wrapper_rel).write_text("// tampered\n", encoding="utf-8")
            self.assertEqual(spec.assess(stage, None, ()).checks[0].status.value, "NOT RUN")

    def test_rtl_tests_stage_requires_instance_when_parameters_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir, run = root / "proj", root / "run"
            run.mkdir()
            project = self._make_project(proj_dir, instance=None)
            self._prepare_run(project, run)
            spec = rtl_tests_stage(project, load_profile(), self._fake_toolchain(root), run)
            stage = run / "stages" / "rtl_tests"
            stage.mkdir(parents=True)
            with self.assertRaises(ValueError):
                spec.prepare(stage)


class RoutedAndPlanVerificationTests(unittest.TestCase):
    def _make_setup(self, root: Path, *, sta_status: str = "succeeded", sta_kind: str | None = None,
                    tamper_sdf: bool = False):
        from chipauto.cli import snapshot_project
        from chipauto.config import load_project
        from chipauto.runner.execution import atomic_write_json, sha256_file
        from chipauto.toolchain import PdkFile, Tool, Toolchain

        proj_dir, run = root / "proj", root / "run"
        proj_dir.mkdir()
        run.mkdir()
        (proj_dir / "dut.v").write_text("module dut(input clk, input rst, output q); endmodule\n", encoding="utf-8")
        (proj_dir / "tb.v").write_text("module tb; endmodule\n", encoding="utf-8")
        (proj_dir / "pads.toml").write_text("schema_version = 1\n", encoding="utf-8")
        (proj_dir / "chip.toml").write_text(
            'schema_version = 1\n[project]\nname = "t"\ntop = "dut"\nsources = ["dut.v"]\n'
            '[technology]\nid = "scl_c1d"\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n'
            'top_cell = "OS0000"\nmode = "development"\ndevelopment_identifiers = true\n'
            '[clock]\nport = "clk"\nperiod_ns = 100.0\nwaveform_ns = [0.0, 50.0]\n'
            'transition_ns = 2.5\nuncertainty_ns = 0.0\n'
            '[reset]\nport = "rst"\nkind = "synchronous"\nactive = "high"\n'
            '[io]\ncorners = ["min", "typ", "max"]\n'
            'inputs = [{ port = "rst", min_ns = 0.0, max_ns = 0.0 }]\n'
            'outputs = [{ port = "q", min_ns = 0.0, max_ns = 0.0, load_pf = 10.0 }]\n'
            '[pads]\nmapping = "pads.toml"\n'
            '[build]\nroot = "builds"\nseed = 1\nthreads = 1\ntimeout_seconds = 60\n'
            '[verification]\nrtl_tests = [{ testbench = "tb.v", expected_passes = 1, instance = "tb.dut" }]\n',
            encoding="utf-8",
        )
        project = load_project(proj_dir / "chip.toml")
        (run / "resolved-project.json").write_text("{}", encoding="utf-8")
        snapshot_project(project, run)

        pnr_dir = run / "stages" / "pnr"
        pnr_dir.mkdir(parents=True)
        (pnr_dir / "routed.v").write_text("module dut_core; endmodule\n", encoding="utf-8")
        (pnr_dir / "floorplan.json").write_text(
            json.dumps({"pads": [{"port": "q", "core_port": "q_b", "dir": "out", "cell": "OPAD04"}]}),
            encoding="utf-8",
        )
        sta_arts = []
        for kind in ("min", "typ", "max"):
            d = run / "stages" / "sta" / kind
            d.mkdir(parents=True)
            sdf = d / "chip.sdf"
            sdf.write_text("(DELAYFILE)\n", encoding="utf-8")
            sta_arts.append({"path": f"stages/sta/{kind}/chip.sdf", "sha256": "0" * 64 if tamper_sdf else sha256_file(sdf)})
        sta_entry = {"id": "sta", "status": sta_status, "artifacts": sta_arts}
        if sta_kind:
            sta_entry["failure_kind"] = sta_kind
        atomic_write_json(run / "execution.json", {
            "stages": [
                {"id": "pnr", "status": "succeeded", "artifacts": [
                    {"path": "stages/pnr/routed.v", "sha256": sha256_file(pnr_dir / "routed.v")},
                    {"path": "stages/pnr/floorplan.json", "sha256": sha256_file(pnr_dir / "floorplan.json")},
                ]},
                sta_entry,
            ],
            "cancelled": False, "complete": True,
        })
        exe = root / "tool.py"
        exe.write_text("pass\n", encoding="utf-8")
        cells = root / "cells.v"
        cells.write_text("module c; endmodule\n", encoding="utf-8")
        tc = Toolchain(
            root / "tc.toml",
            tuple(Tool(n, exe, ("-V",), n, sha256_file(exe)) for n in ("iverilog", "vvp")),
            root, (PdkFile("cells_verilog", cells, sha256_file(cells)),), {}, {},
        )
        return project, tc, run

    def test_routed_tests_verifies_sta_sdf_hashes_and_allows_design_fail_sta(self):
        from chipauto.targets.scl_c1d.stages.simulation import routed_tests_stage
        with tempfile.TemporaryDirectory() as tmp:
            project, tc, run = self._make_setup(Path(tmp), tamper_sdf=True)
            stage = run / "stages" / "routed_tests"
            stage.mkdir(parents=True)
            with self.assertRaises(RuntimeError):
                routed_tests_stage(project, load_profile(), tc, run).prepare(stage)
        with tempfile.TemporaryDirectory() as tmp:
            project, tc, run = self._make_setup(Path(tmp), sta_status="failed", sta_kind="design")
            stage = run / "stages" / "routed_tests"
            stage.mkdir(parents=True)
            routed_tests_stage(project, load_profile(), tc, run).prepare(stage)
            self.assertTrue((stage / "plan.json").is_file())

    def test_routed_tests_rejects_missing_duplicate_unplanned_cases_and_tampered_plan(self):
        from chipauto.targets.scl_c1d.stages.simulation import routed_tests_stage
        with tempfile.TemporaryDirectory() as tmp:
            project, tc, run = self._make_setup(Path(tmp))
            stage = run / "stages" / "routed_tests"
            stage.mkdir(parents=True)
            spec = routed_tests_stage(project, load_profile(), tc, run)
            spec.prepare(stage)
            log = stage / "sim.log"
            log.write_text("PASS: a\n", encoding="utf-8")
            full = [
                {"label": "test0-nodelay", "group": "test0", "expected": 1, "passes": 1, "fails": 0,
                 "sdf_kind": None, "sdf_errors": [], "sdf_unmatched": [], "probe": [2, 0], "log": str(log)},
                *({"label": f"test0-sdf-{k}", "group": "test0", "expected": 1, "passes": 1, "fails": 0,
                   "sdf_kind": k, "sdf_errors": [], "sdf_unmatched": [], "probe": [2, 250], "log": str(log)}
                  for k in ("min", "typ", "max")),
            ]
            # Missing typ/max
            (stage / "sim-results.json").write_text(json.dumps(full[:2]), encoding="utf-8")
            self.assertEqual({c.status.value for c in spec.assess(stage, None, ()).checks}, {"NOT RUN"})
            # Duplicate entry
            (stage / "sim-results.json").write_text(json.dumps(full + [full[0]]), encoding="utf-8")
            self.assertEqual({c.status.value for c in spec.assess(stage, None, ()).checks}, {"NOT RUN"})
            # Unplanned entry
            extra = {**full[0], "label": "test1-extra", "group": "test1"}
            (stage / "sim-results.json").write_text(json.dumps(full + [extra]), encoding="utf-8")
            self.assertEqual({c.status.value for c in spec.assess(stage, None, ()).checks}, {"NOT RUN"})
            # Complete planned set passes
            (stage / "sim-results.json").write_text(json.dumps(full), encoding="utf-8")
            self.assertEqual({c.status.value for c in spec.assess(stage, None, ()).checks}, {"PASS"})
            # Tampered plan.json fails closed
            plan = json.loads((stage / "plan.json").read_text(encoding="utf-8"))
            plan["cases"] = plan["cases"][:2]
            (stage / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            self.assertEqual({c.status.value for c in spec.assess(stage, None, ()).checks}, {"NOT RUN"})


class RoundCFindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ev = Evidence(self.tmp, {"x": "0" * 64})

    def test_f4_run_case_scans_stderr_and_unable_to_match(self):
        from chipauto.runner.execution import CommandResult
        recorded = []

        def fake_run(argv, cwd, timeout_s, env, log_prefix="command"):
            recorded.append((argv, env))
            stdout = cwd / f"{log_prefix}.stdout.log"
            stderr = cwd / f"{log_prefix}.stderr.log"
            if log_prefix == "compile":
                stdout.write_text("", encoding="utf-8")
                stderr.write_text("", encoding="utf-8")
            else:
                stdout.write_text("PASS: a\nCHIPAUTO_PROBE changes=2 min_delay_ps=100\n", encoding="utf-8")
                stderr.write_text(
                    "SDF WARNING: a.sdf:10: Unable to match ModPath A -> Y\n"
                    "SDF ERROR: bad path\n",
                    encoding="utf-8",
                )
            return CommandResult(tuple(argv), str(cwd), 0, False, False, None, str(stdout), str(stderr), "", 0.1)

        with patch("chipauto.signoff.sim.run_command", side_effect=fake_run):
            out = sim.run_case(self.tmp, "c1", Path("/opt/icarus/bin/iverilog"), Path("/opt/icarus/bin/vvp"),
                               [self.tmp / "a.v"], ["tb"], sdf_kind="max")
        self.assertTrue(any("Unable to match" in line for line in out["sdf_unmatched"]), out)
        self.assertEqual(out["sdf_errors"], ["SDF ERROR: bad path"])

    def test_f5_helper_avoids_32bit_overflow_when_no_changes(self):
        text = sim.helper_module("tb.dut", None, "clk", ("q",))
        self.assertNotIn("min_d = 1.0e9", text)
        self.assertIn("changes ? $rtoi(min_d * 1000.0) : -1", text)

    def test_f6_icarus_sdf_balanced_scanner(self):
        src = self.tmp / "in.sdf"
        dst = self.tmp / "out.sdf"
        raw = (
            "(DELAYFILE\n"
            "  (CELL (CELLTYPE \"AND2\") (INSTANCE u1)\n"
            "    (DELAY (ABSOLUTE\n"
            "      (COND B1 == 1'b0 (IOPATH A1 X (0.123::0.456) (0.7::0.8)))\n"
            "      (COND (A1 == 1'b0) & (A2 == 1'b1)\n"
            "       (IOPATH B1 X (1.0::2.0) (1.0::2.0)))\n"
            "      (COND (~&A1 || (B1 && C1)) | \"x & y\"\n"
            "       (IOPATH C1 X (0.5::0.6) (0.5::0.6)))\n"
            "      (COND (A1 == 1'b0 && A2 == 1'b1)\n"
            "       (IOPATH D1 X (0.2::0.3) (0.2::0.3)))\n"
            "    ))\n"
            "  )\n"
            ")\n"
        )
        src.write_text(raw, encoding="utf-8")
        record = sim.icarus_sdf(src, dst)
        out = dst.read_text(encoding="utf-8")
        self.assertEqual(record["conditions_rewritten"], 3)
        self.assertIn("(COND (B1 == 1'b0) (IOPATH A1 X (0.123::0.456) (0.7::0.8)))", out)
        self.assertIn("(COND ((A1 == 1'b0) && (A2 == 1'b1))\n       (IOPATH B1 X (1.0::2.0) (1.0::2.0)))", out)
        self.assertIn("(COND ((~&A1 || (B1 && C1)) || \"x & y\")\n       (IOPATH C1 X (0.5::0.6) (0.5::0.6)))", out)
        self.assertIn("(COND (A1 == 1'b0 && A2 == 1'b1)\n       (IOPATH D1 X (0.2::0.3) (0.2::0.3)))", out)
        self.assertEqual(out.count("("), out.count(")"))

        bad = self.tmp / "bad.sdf"
        bad.write_text("(DELAYFILE (CELL (COND A == 1'b0 (IOPATH A X (1::1)))\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            sim.icarus_sdf(bad, self.tmp / "bad_out.sdf")

    def test_f7_icarus_cell_models_multiline_and_trailing_code(self):
        src = self.tmp / "cells.v"
        dst = self.tmp / "cells_out.v"
        src.write_text(
            "specify\n  if (E) (posedge CLK => (Q +: D)) = 0;\n  if (E) (R => Q) = 0;\n"
            "  // ifnone (posedge Fake => (Q +: D)) = 0;\n"
            "  ifnone (A => Y) = 0;\n"
            "  ifnone (posedge CLK => (Q +: D))\n"
            "    = (0, 0);\n"
            "  ifnone (negedge R => (Q +: 1'b0)) = 0; endspecify\n",
            encoding="utf-8",
        )
        record = sim.icarus_cell_models(src, dst)
        out = dst.read_text(encoding="utf-8")
        self.assertEqual(record["removed_edge_ifnone_paths"], 2)
        self.assertIn("// ifnone (posedge Fake => (Q +: D)) = 0;", out)
        self.assertIn("ifnone (A => Y) = 0;", out)
        self.assertIn("endspecify", out)
        self.assertNotIn("= (0, 0);", out)
        self.assertNotIn("negedge R", out)

    def test_f12_and_f16_run_case_flags_and_path(self):
        from chipauto.runner.execution import CommandResult
        seen = []

        def fake_run(argv, cwd, timeout_s, env, log_prefix="command"):
            seen.append((argv, env))
            stdout = cwd / f"{log_prefix}.stdout.log"
            stderr = cwd / f"{log_prefix}.stderr.log"
            stdout.write_text("PASS: a\n" if log_prefix == "sim" else "", encoding="utf-8")
            stderr.write_text("", encoding="utf-8")
            return CommandResult(tuple(argv), str(cwd), 0, False, False, None, str(stdout), str(stderr), "", 0.1)

        with patch("chipauto.signoff.sim.run_command", side_effect=fake_run):
            sim.run_case(self.tmp, "plain", Path("/opt/icarus/bin/iverilog"), Path("/opt/vvp/bin/vvp"),
                         [self.tmp / "a.v"], ["tb"], defines=("FOO=1",))
            sim.run_case(self.tmp, "timed", Path("/opt/icarus/bin/iverilog"), Path("/opt/vvp/bin/vvp"),
                         [self.tmp / "a.v"], ["tb"], sdf_kind="max")
        plain_argv, plain_env = seen[0]
        timed_argv, _ = seen[2]
        self.assertIn("-gno-specify", plain_argv)
        self.assertNotIn("-gspecify", plain_argv)
        self.assertIn("-DFOO=1", plain_argv)
        self.assertIn("-gspecify", timed_argv)
        self.assertIn("-ginterconnect", timed_argv)
        self.assertIn(str(Path("/opt/icarus/bin")), plain_env["PATH"].split(os.pathsep))
        self.assertIn(str(Path("/opt/vvp/bin")), plain_env["PATH"].split(os.pathsep))

    def test_f13_and_f15_stage_inputs_defines_and_timeouts(self):
        from chipauto.targets.scl_c1d.stages.simulation import routed_tests_stage
        from chipauto.config import load_project
        from chipauto.cli import snapshot_project
        from chipauto.runner.execution import atomic_write_json, sha256_file
        root = self.tmp / "proj"
        run = self.tmp / "run"
        run.mkdir()
        (root / "rtl/inc").mkdir(parents=True)
        (root / "tb").mkdir(parents=True)
        (root / "rtl/inc/defs.vh").write_text("`define OK 1\n", encoding="utf-8")
        (root / "rtl/dut.v").write_text("module dut(input clk, input rst, output q); assign q = rst; endmodule\n", encoding="utf-8")
        (root / "tb/tb.v").write_text("module tb; endmodule\n", encoding="utf-8")
        (root / "pads.toml").write_text("schema_version = 1\n", encoding="utf-8")
        (root / "chip.toml").write_text(
            """schema_version = 1
[project]
name = "f13-demo"
top = "dut"
sources = ["rtl/dut.v"]
include_dirs = ["rtl/inc"]
defines = ["USE_FAST=1"]
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "OS0000"
mode = "development"
development_identifiers = true
[clock]
port = "clk"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 2.5
uncertainty_ns = 0.0
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [{ port = "rst", min_ns = 0.0, max_ns = 0.0 }]
outputs = [{ port = "q", min_ns = 0.0, max_ns = 0.0, load_pf = 10.0 }]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
rtl_tests = [{ testbench = "tb/tb.v", expected_passes = 1, instance = "tb.dut" }]
""",
            encoding="utf-8",
        )
        project = load_project(root / "chip.toml")
        (run / "resolved-project.json").write_text("{}", encoding="utf-8")
        snapshot_project(project, run)
        fake = self.tmp / "tool.exe"
        fake.write_text("x", encoding="utf-8")
        digest = sha256_file(fake)
        tc = types.SimpleNamespace(
            tool=lambda n: types.SimpleNamespace(executable=fake, sha256=digest),
            pdk_file=lambda n: types.SimpleNamespace(path=fake, sha256=digest),
        )
        rtl_spec = rtl_tests_stage(project, load_profile(), tc, run)
        rtl_dir = run / "stages/rtl_tests"
        rtl_dir.mkdir(parents=True)
        rtl_spec.prepare(rtl_dir)
        plan = json.loads((rtl_dir / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["cases"][0]["defines"], ["USE_FAST=1"])
        self.assertTrue(plan["cases"][0]["include_dirs"])
        log = rtl_dir / "sim.log"
        log.write_text("PASS: ok\n", encoding="utf-8")
        (rtl_dir / "sim-results.json").write_text(json.dumps([
            {"label": "test0", "group": "test0", "expected": 1, "passes": 1, "fails": 0, "sdf_kind": None, "log": str(log)}
        ]), encoding="utf-8")
        rtl_check = rtl_spec.assess(rtl_dir, None, ()).checks[0]
        self.assertEqual(rtl_check.status.value, "PASS")
        self.assertIn("source0", rtl_check.input_hashes)
        self.assertIn("testbench0", rtl_check.input_hashes)

        # Routed tests stage timeout must exceed 4 * (300 + 600) for one testbench
        routed_spec = routed_tests_stage(project, load_profile(), tc, run)
        self.assertGreaterEqual(routed_spec.timeout_s, 4 * (300 + 600))

    def test_f19_pad_shell_and_probe_logs_and_corners(self):
        with self.assertRaises(ValueError):
            pad_shell("t", "t_core", [
                {"port": "a", "core_port": "a", "dir": "in", "cell": "IPAD2D"},
                {"port": "a[0]", "core_port": "a[0]", "dir": "in", "cell": "IPAD2D"},
            ], load_profile())
        with self.assertRaises(ValueError):
            pad_shell("t", "t_core", [
                {"port": "core", "core_port": "core", "dir": "in", "cell": "IPAD2D"},
            ], load_profile())

        # Missing/None log must not crash assess_probe
        plain = case("nodelay", probe=(2, 0), log=None)
        timed = [case("sdf-max", probe=(2, 0), sdf_kind="max", log=None)]
        self.assertEqual(sim.assess_probe(self.ev, plain, timed).status.value, "NOT RUN")

        # _assess must require all three SDF corners for sdf_annotation_probe
        from chipauto.targets.scl_c1d.stages.simulation import _assess
        log = self.tmp / "sim.log"
        log.write_text("PASS: ok\n", encoding="utf-8")
        rows = [
            {"label": "test0-nodelay", "group": "test0", "expected": 1, "passes": 1, "fails": 0,
             "sdf_kind": None, "sdf_errors": [], "sdf_unmatched": [], "probe": [2, 0], "log": str(log)},
            {"label": "test0-sdf-max", "group": "test0", "expected": 1, "passes": 1, "fails": 0,
             "sdf_kind": "max", "sdf_errors": [], "sdf_unmatched": [], "probe": [2, 200], "log": str(log)},
        ]
        (self.tmp / "sim-results.json").write_text(json.dumps(rows), encoding="utf-8")
        plan = {"cases": [{"label": r["label"], "group": r["group"], "expected": 1, "sdf_kind": r["sdf_kind"]} for r in rows]}
        checks = {c.id: c for c in _assess(self.tmp, self.tmp, {"plan": "0" * 64}, ("routed_tests", "sdf_annotation_probe"), plan).checks}
        self.assertEqual(checks["sdf_annotation_probe"].status.value, "NOT RUN")


if __name__ == "__main__":
    unittest.main()
