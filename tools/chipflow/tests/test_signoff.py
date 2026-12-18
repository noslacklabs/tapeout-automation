"""Shared signoff checks (chipflow.signoff) and the SCL extraction/STA stages that use them.

A scripted stand-in for OpenSTA writes the planned reports, so no PDK is needed.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
from pathlib import Path
import stat
import sys
import tempfile
import types
import os
import unittest

from chipflow.runner.execution import CommandResult
from chipflow.signoff import runner, spef, sta
from chipflow.signoff.evidence import Evidence
from chipflow.targets.scl_c1d.profile import load_profile
from chipflow.targets.scl_c1d.stages import signoff as scl_signoff

FAKE_STA = r'''#!PYTHON
import os, sys
from pathlib import Path
mode = os.environ.get("FAKE_STA_MODE") or Path(__file__).with_name("mode.txt").read_text().strip()
corner = Path.cwd().name
ports = {"clk": "input", "a": "input", "y_b": "output"}
setup = -1e-9 if mode == "setup" and corner == "max" else 2e-9
Path("summary.txt").write_text("\n".join([
    "clocks 1", "clock clk 100.000000", *(f"port {p} {d}" for p, d in ports.items()), "cells 3", "timed_cells 2",
    "endpoints 2", f"setup_ws_s {setup}", "hold_ws_s 1e-10", f"setup_vio {1 if setup < 0 else 0}", "hold_vio 0",
    "slew_vio 0", "cap_vio 0", "fanout_vio 0"] + ([] if mode == "truncated" else ["done 1"])) + "\n")
Path("check_setup.rpt").write_text("")
Path("annotation.rpt").write_text("Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n")
Path("limits.rpt").write_text("")
Path("chip.sdf").write_text('(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns) (CELL (CELLTYPE "t") (INSTANCE))'
                            '(CELL (CELLTYPE "INV") (INSTANCE u0) (DELAY (ABSOLUTE (IOPATH A Y (0.2::0.3) (0.2::0.3)))))'
                            '(CELL (CELLTYPE "DFF") (INSTANCE u1) (DELAY (ABSOLUTE (IOPATH CK Q (0.4::0.5) (0.4::0.5))))))\n')
'''

SPEF = """*SPEF "ieee 1481-1999"
*DESIGN "demo"
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY

*NAME_MAP
*1 a

*D_NET *1 0.0125
*CONN
*END
"""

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


POSIX_ONLY = unittest.skipIf(os.name == "nt", "uses POSIX shell stand-ins for EDA tools; the open toolchain is Linux-only")


def fake_sta(directory: Path, mode: str = "clean") -> Path:
    path = directory / "sta"
    path.write_text(FAKE_STA.replace("PYTHON", sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    (directory / "mode.txt").write_text(mode)
    return path


class SpefTests(unittest.TestCase):
    def test_totals_units_and_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.spef").write_text(SPEF)
            data = spef.read_spef(root / "a.spef")
            self.assertEqual(data["nets"], {"a": 0.0125})
            self.assertAlmostEqual(spef.total_capacitance_pf(data), 0.0125)
            ev = Evidence(root, {"x": "0" * 64})
            checks, _ = spef.check_spef(ev, [root / "a.spef"], "demo", {"a"}, [])
            self.assertEqual([c.status.value for c in checks], ["PASS", "PASS", "PASS"])
            checks, _ = spef.check_spef(ev, [root / "a.spef"], "demo", {"a", "b"}, [])
            self.assertEqual(checks[2].status.value, "FAIL")
            checks, _ = spef.check_spef(ev, [root / "a.spef"], "other", {"a"}, [])
            self.assertEqual({c.status.value for c in checks}, {"NOT RUN"})
            (root / "a.spef").write_text(SPEF.replace("*C_UNIT 1 PF\n", ""))
            checks, _ = spef.check_spef(ev, [root / "a.spef"], "demo", {"a"}, [])
            self.assertEqual(checks[1].status.value, "FAIL")
            self.assertEqual(spef.check_spef(ev, [], "demo", {"a"}, [])[0][0].status.value, "NOT RUN")


class StaTests(unittest.TestCase):
    def run_plan(self, mode: str):
        tmp = Path(tempfile.mkdtemp())
        exe = fake_sta(tmp, mode)
        work = tmp / "work"
        work.mkdir()
        plan = {"executable": str(exe), "top": "t", "netlist": str(tmp / "n.v"), "sdc": str(tmp / "c.sdc"),
                "corners": [{"name": k, "kind": k, "liberty": [str(tmp / f"{k}.lib")], "spef": str(tmp / "a.spef")}
                            for k in ("min", "typ", "max")]}
        (work / "plan.json").write_text(json.dumps(plan))
        import os
        old = os.getcwd()
        os.chdir(work)
        try:
            code = runner.main(["plan.json"])
        finally:
            os.chdir(old)
        corners = tuple(sta.StaCorner(c["name"], c["kind"], (Path(c["liberty"][0]),), Path(c["spef"])) for c in plan["corners"])
        result = CommandResult(("x",), str(work), code, False, False, None, "", "", "", 0.0)
        runs = [(c, result, work / c.name) for c in corners]
        checks = sta.assess_sta(Evidence(tmp, {"x": "0" * 64}), runs, "clk", 100.0, {"a"}, {"y_b"}, "test")
        return code, {c.id: c.status.value for c in checks}

    @POSIX_ONLY
    def test_clean_corners_pass_with_sdf_per_kind(self):
        code, found = self.run_plan("clean")
        self.assertEqual(code, 0)
        for check in (*sta.TIMING_IDS, "sdf_min", "sdf_typ", "sdf_max"):
            self.assertEqual(found[check], "PASS", check)

    @POSIX_ONLY
    def test_negative_setup_fails(self):
        code, found = self.run_plan("setup")
        self.assertEqual((code, found["timing_setup"], found["timing_hold"]), (0, "FAIL", "PASS"))

    @POSIX_ONLY
    def test_single_precision_period_matches_the_project_clock(self):
        # OpenSTA reads a 9.4 ns period back as 9.400001; found by the agent seed runs.
        self.assertTrue(sta._same_clock([("tick", 9.400001)], "tick", 9.4))
        self.assertTrue(sta._same_clock([("tick", 9.4e-9)], "tick", 9.4))
        self.assertFalse(sta._same_clock([("tick", 9.5)], "tick", 9.4))
        self.assertFalse(sta._same_clock([("clk", 9.4)], "tick", 9.4))
        self.assertFalse(sta._same_clock([("tick", 9.4), ("b", 1.0)], "tick", 9.4))

    def test_incomplete_summary_is_not_run(self):
        code, found = self.run_plan("truncated")
        self.assertEqual(code, 1)
        self.assertEqual(set(found.values()), {"NOT RUN"})

    def test_script_reads_spef_and_lefs_and_rejects_unsafe_paths(self):
        corner = sta.StaCorner("max", "max", (Path("/l/slow.lib"),), Path("/p/x.spef"))
        script = sta.sta_script("top", Path("/n.v"), Path("/c.sdc"), corner, (Path("/t.lef"),))
        self.assertLess(script.index("read_lef {/t.lef}"), script.index("read_liberty {/l/slow.lib}"))
        self.assertIn("read_spef {/p/x.spef}", script)
        with self.assertRaises(ValueError):
            sta.sta_script("top", Path("/n[1].v"), Path("/c.sdc"), corner)


@POSIX_ONLY
class SclSignoffStageTests(unittest.TestCase):
    def stubs(self):
        project = types.SimpleNamespace(top="demo", clock=types.SimpleNamespace(port="clk", period_ns=100.0),
                                        resources=types.SimpleNamespace(timeout_seconds=60.0, seed=1, threads=1))
        tool = types.SimpleNamespace(executable=Path("/bin/true"), sha256="0" * 64, name="openroad")
        toolchain = types.SimpleNamespace(tool=lambda name: tool)
        return project, toolchain

    def test_extraction_checks_spef_against_routed_def(self):
        project, toolchain = self.stubs()
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            stage = run / "stages" / "extraction"
            stage.mkdir(parents=True)
            (stage / "routed.def").write_text(DEF)
            (stage / "rcx.rules").write_text("rules")
            (stage / "core.spef").write_text(SPEF)
            spec = scl_signoff.extraction_stage(project, load_profile(), toolchain, run)
            assessment = spec.assess(stage, None, ())
            self.assertEqual([c.status.value for c in assessment.checks], ["PASS", "PASS", "PASS"])
            self.assertIsNone(assessment.failure_kind)
            self.assertAlmostEqual(json.loads((stage / "extraction-summary.json").read_text())["total_capacitance_pf"], 0.0125)
            self.assertIn("extract_parasitics -ext_model_file rcx.rules", scl_signoff.extraction_script())

    def test_sta_stage_fails_validation_by_profile_limitation_and_labels_timing(self):
        project, toolchain = self.stubs()
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            stage = run / "stages" / "sta"
            stage.mkdir(parents=True)
            (run / "stages" / "extraction").mkdir()
            (run / "stages" / "extraction" / "extraction-summary.json").write_text(json.dumps({"total_capacitance_pf": 0.1374}))
            for name in ("routed.v", "route.sdc", "core.spef"):
                (stage / name).write_text("x")
            (stage / "floorplan.json").write_text(json.dumps({"pads": [
                {"core_port": "clk", "dir": "in"}, {"core_port": "a", "dir": "in"}, {"core_port": "y_b", "dir": "out"}]}))
            exe = fake_sta(run)
            plan = {"executable": str(exe), "top": "demo_core", "netlist": str(stage / "routed.v"), "sdc": str(stage / "route.sdc"),
                    "lefs": [], "corners": [{"name": k, "kind": k, "liberty": [str(stage / f"core_{k}.lib")], "spef": str(stage / "core.spef")}
                                            for k in ("min", "typ", "max")]}
            (stage / "plan.json").write_text(json.dumps(plan))
            import os
            old = os.getcwd()
            os.chdir(stage)
            try:
                code = runner.main(["plan.json"])
            finally:
                os.chdir(old)
            self.assertEqual(code, 0)
            spec = scl_signoff.sta_stage(project, load_profile(), toolchain, run)
            result = CommandResult(("x",), str(stage), 0, False, False, None, "", "", "", 0.0)
            assessment = spec.assess(stage, result, ())
            found = {c.id: c for c in assessment.checks}
            self.assertEqual(found["parasitic_validation"].status.value, "FAIL")
            self.assertIn("SCL-C1D-RCX-001", found["parasitic_validation"].message)
            self.assertIn("0.1374 pF", found["parasitic_validation"].message)
            self.assertEqual(found["timing_setup"].status.value, "PASS")
            self.assertIn("unvalidated", found["timing_setup"].message)
            self.assertEqual(assessment.failure_kind, "design")
            self.assertEqual(found["sdf_max"].status.value, "PASS")


if __name__ == "__main__":
    unittest.main()
