"""Shared signoff checks (chipauto.signoff) and the SCL extraction/STA stages that use them.

A scripted stand-in for OpenSTA writes the planned reports, so no PDK is needed.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import types
import os
import unittest
from unittest import mock

from chipauto.runner.execution import CommandResult
from chipauto.signoff import estimate, runner, spef, sta
from chipauto.signoff.evidence import Evidence
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages import signoff as scl_signoff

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
    "slew_vio 0", "cap_vio 0", "fanout_vio 0", "report_files 5"] + ([] if mode == "truncated" else ["done 1"])) + "\n")
Path("check_setup.rpt").write_text("")
Path("annotation.rpt").write_text("Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n")
Path("limits.rpt").write_text("")
for kind in ("min", "max"):
    slack = "-1 slack (VIOLATED)" if setup < 0 and kind == "max" else "1 slack (MET)"
    Path(kind + ".rpt").write_text(f"Startpoint: a\nEndpoint: y_b\nPath Type: {kind}\n{slack}\n")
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
    def test_leading_spef_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.spef"
            path.write_text("\n  // generated\n\n" + SPEF)
            self.assertEqual(spef.read_spef(path)["problems"], [])

    def test_unusable_totals(self):
        for scale, value in ((0, 1), (-1, 1), (float("nan"), 1), (1, float("inf")), (1e300, 1e300)):
            with self.subTest(scale=scale, value=value):
                data = {"units": {"C_UNIT": (scale, "PF")}, "nets": {"a": value}}
                self.assertIsNone(spef.total_capacitance_pf(data))

    def test_rc_nodes_and_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.spef"

            def statuses(text):
                path.write_text(text)
                checks, _ = spef.check_spef(Evidence(path.parent, {"x": "0" * 64}), [path], "demo", {"a"}, [])
                return {c.status.value for c in checks}

            for line in ("*CAP\n1 *999:1 1", "*RES\n1 *1:2 *888:1 1", "*CAP\n1 *1:2 *999:3 1",
                         "*RES\n1 *1: *1:A 1"):
                with self.subTest(line=line):
                    self.assertEqual(statuses(SPEF.replace("*END", line + "\n*END")), {"NOT RUN"})
            for scale in ("0", "1e999", "."):
                with self.subTest(scale=scale):
                    self.assertEqual(statuses(SPEF.replace("1 PF", scale + " PF")), {"NOT RUN"})
            good = SPEF.replace("1 PF", "1.0 PF").replace("*END", "*CAP\n1 *1:1 a 1\n*RES\n1 a *1:1 3\n*END")
            self.assertEqual(statuses(good), {"PASS"})

    def test_capacitance_and_resistance_values_must_be_finite_nonnegative(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.spef"

            def statuses(text):
                path.write_text(text)
                checks, _ = spef.check_spef(Evidence(path.parent, {"x": "0" * 64}), [path], "demo", {"a"}, [])
                return {c.status.value for c in checks}

            for bad in (
                SPEF.replace("*D_NET *1 0.0125", "*D_NET *1 -0.01"),
                SPEF.replace("*END", "*CAP\n1 *1:1 notanumber\n*END"),
                SPEF.replace("*END", "*CAP\n1 *1:1 -1.0e-3\n*END"),
                SPEF.replace("*END", "*CAP\n1 *1:1 *1:2 nan\n*END"),
                SPEF.replace("*END", "*RES\n1 *1:1 *1:2 -2.5\n*END"),
                SPEF.replace("*END", "*RES\n1 *1:1 *1:2 inf\n*END"),
            ):
                with self.subTest(bad=bad):
                    self.assertEqual(statuses(bad), {"NOT RUN"})

            valid = SPEF.replace(
                "*END",
                "*CAP\n1 *1:1 1.25e-3\n2 *1:1 *1:2 2.5E-4\n*RES\n1 *1:1 *1:2 3.2e+1\n*END",
            )
            self.assertEqual(statuses(valid), {"PASS"})

    def test_def_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.def").write_text(DEF.replace("demo", "other"))
            (root / "a.spef").write_text(SPEF)
            checks, _ = spef.check_spef(Evidence(root, {"x": "0" * 64}), [root / "a.spef"], "demo", {"a"}, [root / "a.def"])
            self.assertEqual({c.status.value for c in checks}, {"NOT RUN"})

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

    def test_spef_l_unit_h(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "a.spef"
            ev = Evidence(root, {"x": "0" * 64})
            path.write_text(SPEF.replace("*L_UNIT 1 HENRY", "*L_UNIT 1 H"))
            checks, data = spef.check_spef(ev, [path], "demo", {"a"}, [])
            self.assertEqual(checks[1].status.value, "PASS", checks[1].message)
            self.assertEqual(data[path]["units"]["L_UNIT"], (1.0, "H"))

    def test_extraction_normalizes_escaped_def_net_names(self):
        project = types.SimpleNamespace(top="demo", resources=types.SimpleNamespace(timeout_seconds=60))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            stage = run / "stages/extraction"
            stage.mkdir(parents=True)
            (stage / "rcx.rules").write_text("rules")
            (stage / "routed.def").write_text(
                DEF.replace("demo", "demo_core").replace("NET a", "NET a\\[0\\]").replace("- a ( PIN a )", "- a\\[0\\] ( PIN a )")
            )
            (stage / "core.spef").write_text(SPEF.replace("demo", "demo_core").replace("*1 a", "*1 a\\[0\\]"))
            spec = scl_signoff.extraction_stage(project, load_profile(), chain, run)
            checks = {c.id: c.status.value for c in spec.assess(stage, None, ()).checks}
            self.assertEqual(checks["parasitic_coverage"], "PASS")


SDC = "set_input_delay -clock {clk} 2 [get_ports {a}]\nset_load 3 [get_ports {y_b}]\n"


def prepare_sta(run, stage, project, chain, routed=SDC, *, raw="0.0125", scale="1", profile=None, extra_net=""):
    spec = scl_signoff.sta_stage(project, profile or load_profile(), chain, run)
    (run / "resolved-project.json").write_text("{}")
    files = {"floorplan.json": json.dumps({"pads": [
        {"core_port": "clk", "dir": "in"}, {"core_port": "a", "dir": "in"}, {"core_port": "y_b", "dir": "out"}]}),
        "impl.sdc": SDC, "route.sdc": routed,
        "tech.lef": TECH_LEF.replace("PICOFARADS 1", f"PICOFARADS {scale}"),
        "routed.def": DEF.replace("demo", "demo_core"),
        "core.spef": SPEF.replace("demo", "demo_core").replace("0.0125", raw).replace(
            "*END", f"*CAP\n1 a {raw}\n*RES\n1 a u0:A 5\n*END") + extra_net}

    def copy(run, stage, producer, name, dest):
        path = stage / dest
        path.write_text(files.get(dest, "test"))
        return {"path": dest, "id": name, "sha256": scl_signoff.sha256_file(path), "bytes": path.stat().st_size}

    tool = {"id": "demo", "executable_sha256": "0" * 64, "version_evidence": "tool.json"}
    with mock.patch.object(scl_signoff, "verified_tool", return_value=tool), \
         mock.patch.object(scl_signoff, "copy_verified_dependency", side_effect=copy):
        spec.prepare(stage)
    return spec


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.result = CommandResult((), str(self.root), 0, False, False, None,
                                    str(self.root / "command.stdout.log"), "", "", 0)
        (self.root / "command.stdout.log").write_text("")
        self.runs = []
        exe = fake_sta(self.root)
        for kind in ("min", "typ", "max"):
            folder = self.root / kind
            folder.mkdir()
            subprocess.run([sys.executable, str(exe)], cwd=folder, check=True)
            corner = sta.StaCorner(kind, kind, (Path("demo.lib"),), Path("demo.spef"))
            self.runs.append((corner, self.result, folder))

    def assess(self):
        checks = sta.assess_sta(Evidence(self.root, {"x": "0" * 64}), self.runs, "clk", 100, {"a"}, {"y_b"}, "test")
        return {c.id: c.status.value for c in checks}

    def test_bad_extraction(self):
        project = types.SimpleNamespace(top="demo", resources=types.SimpleNamespace(timeout_seconds=60))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        spec = scl_signoff.extraction_stage(project, load_profile(), chain, self.root)
        (self.root / "rcx.rules").write_text("rules")
        for design, error in (("other", ""), ("demo_core", "ERROR: stopped")):
            (self.root / "routed.def").write_text(DEF.replace("demo", design))
            (self.root / "core.spef").write_text(SPEF.replace("demo", design))
            (self.root / "command.stdout.log").write_text(error)
            with self.subTest(design=design):
                self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_empty_plan(self):
        path = self.root / "plan.json"
        path.write_text(json.dumps(dict(executable="demo", top="t", netlist="n", sdc="s", corners=[])))
        with mock.patch.object(Path, "write_text"):
            self.assertNotEqual(runner.main([str(path)]), 0)

    def test_corner_inventory(self):
        self.assertEqual(set(self.assess().values()), {"PASS"})
        self.runs.pop()
        self.assertEqual(set(self.assess().values()), {"NOT RUN"})
        self.runs.append(self.runs[0])
        self.assertEqual(set(self.assess().values()), {"NOT RUN"})

    def test_conflicting_summary(self):
        path = self.root / "min/summary.txt"
        clean = path.read_text()
        for bad in ("setup_ws_s -1\n" + clean, "clocks 2\n" + clean, clean.replace("done 1", "done 0"),
                    clean.replace("clocks 1", "clocks 2"), clean.replace("cells 3", "cells nan"),
                    clean.replace("hold_vio 0", "hold_vio 0.5")):
            with self.subTest(bad=bad):
                path.write_text(bad)
                self.assertEqual(self.assess()["timing_coverage"], "NOT RUN")

    def test_limit_contradictions(self):
        path = self.root / "min/limits.rpt"
        for row in ("U/Y 2 3 -1 (VIOLATED)", "U/Y 2 3 -1 (MET)"):
            with self.subTest(row=row):
                path.write_text("max slew\n" + row + "\n")
                self.assertEqual(self.assess()["timing_limits"], "NOT RUN")

    def test_error_log(self):
        (self.root / "typ/sta.stderr.log").write_text("[ERROR STA-0001] stopped")
        self.assertEqual(self.assess()["timing_setup"], "NOT RUN")

    def test_rounded_violation_count(self):
        path = self.root / "max/summary.txt"
        path.write_text(path.read_text().replace("1e-10", "-0.00").replace("hold_vio 0", "hold_vio 1"))
        report = path.parent / "min.rpt"
        report.write_text(report.read_text().replace("1 slack (MET)", "-0.00 slack (VIOLATED)"))
        self.assertEqual(self.assess()["timing_hold"], "FAIL")

    def test_duplicate_annotation(self):
        path = self.root / "typ/annotation.rpt"
        path.write_text(path.read_text() + "Found 1 unannotated drivers.\n U/Y\n")
        self.assertEqual(self.assess()["timing_coverage"], "NOT RUN")

    def test_missing_path_reports(self):
        for _, _, folder in self.runs:
            for name in ("min.rpt", "max.rpt"):
                (folder / name).unlink()
        self.assertEqual(self.assess()["timing_setup"], "NOT RUN")

    def test_conflicting_path_status(self):
        path = self.root / "min/min.rpt"
        path.write_text(path.read_text().replace("1 slack (MET)", "-0.00 slack (VIOLATED)"))
        self.assertEqual(self.assess()["timing_hold"], "NOT RUN")

    def test_missing_limit_details(self):
        path = self.root / "min/summary.txt"
        path.write_text(path.read_text().replace("cap_vio 0", "cap_vio 1"))
        self.assertEqual(self.assess()["timing_limits"], "NOT RUN")
        (path.parent / "limits.rpt").write_text("max capacitance\nU/Y 2 3 -1 (VIOLATED)\n")
        self.assertEqual(self.assess()["timing_limits"], "FAIL")

    def test_sta_input_drift_between_corners(self):
        netlist = self.root / "netlist.v"
        netlist.write_text("before")

        def change(*args, **kwargs):
            netlist.write_text("after")
            return self.result

        with mock.patch.object(sta, "run_command", side_effect=change):
            runs = sta.run_sta(self.root / "run", Path("tool"), {}, "t", netlist, self.root / "c.sdc",
                               tuple(c for c, _, _ in self.runs))
        self.assertFalse(all(result.succeeded for _, result, _ in runs))

    def test_incomplete_path(self):
        (self.root / "max/max.rpt").write_text("1 slack (MET)\n")
        self.assertEqual(self.assess()["timing_setup"], "NOT RUN")

    def test_routed_sdc(self):
        project = types.SimpleNamespace(top="demo", clock=types.SimpleNamespace(port="clk", period_ns=100),
                                        resources=types.SimpleNamespace(timeout_seconds=60, seed=1, threads=1))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        rows = [{"corner": c.name, "returncode": 0, "timed_out": False} for c, _, _ in self.runs]
        (self.root / "sta-runs.json").write_text(json.dumps(rows))
        split = ("set_input_delay 2 -rise -clock [get_clocks {clk}] [get_ports {a}]\n"
                 "set_input_delay 2 -fall -clock [get_clocks {clk}] [get_ports {a}]\n"
                 "set_load -min 3 [get_ports {y_b}]\nset_load -max 3 [get_ports {y_b}]\n")
        for routed in (split, split.replace("-fall", "-rise"), split.replace("-max 3", "-max 50"),
                       SDC.replace("-clock", "-clock_fall -clock")):
            with self.subTest(routed=routed):
                spec = prepare_sta(self.root, self.root, project, chain, routed)
                assessment = spec.assess(self.root, self.result, ())
                self.assertEqual(assessment.failure_kind, "design" if routed == split else "infrastructure")

    def test_unloaded_query_handles_pins_without_a_net(self):
        try:
            from tkinter import Tcl
            tcl = Tcl()
        except Exception as exc:
            self.skipTest(f"no Tcl interpreter: {exc}")
        script = sta.sta_script("demo", Path("n.v"), Path("c.sdc"), self.runs[0][0])
        query = next(line for line in script.splitlines() if "unloaded " in line)
        # OpenSTA gives the one-item list NULL for a pin the netlist leaves out.
        tcl.eval("""
            array set net {load/Y NULL load/A n1 ff/QB n2 ff/Q n1 float/A n3 bare/A NULL}
            array set dir {load/Y output load/A input ff/QB output ff/Q output float/A input bare/A input}
            proc get_cells {args} { return {load ff float bare} }
            proc get_nets {args} { global net; return $net([lindex $args end]) }
            proc get_ports {args} { return {} }
            proc get_property {pin name} { global dir; return $dir($pin) }
            proc get_full_name {pin} { return $pin }
            proc get_pins {args} {
                global net; set of [lindex $args end]; set found {}
                foreach p [lsort [array names net]] {
                    if {[string match "$of/*" $p] || ($of ne "NULL" && $net($p) eq $of)} { lappend found $p }
                }
                return $found
            }
            set rows {}
            rename puts tcl_puts
            proc puts {channel text} { global rows; lappend rows $text }
            set out summary
        """)
        tcl.eval(query)
        rows = tcl.splitlist(tcl.eval("set rows"))
        self.assertEqual(sorted(rows), ["undriven float/A", "unloaded ff/QB", "unloaded load/Y"])

    def test_unloaded_requires_output_and_complete_annotation(self):
        script = sta.sta_script("demo", Path("n.v"), Path("c.sdc"), self.runs[0][0])
        unloaded = next(line for line in script.splitlines() if "unloaded " in line)
        self.assertIn("direction", unloaded)
        self.assertIn("output", unloaded)
        folder = self.root / "min"
        path = folder / "summary.txt"
        path.write_text("unloaded u1/Q\n" + path.read_text())
        (folder / "annotation.rpt").write_text("Found 0 unannotated drivers.\nFound 1 partially unannotated drivers.\n u1/Q\n")
        self.assertEqual(self.assess()["timing_coverage"], "FAIL")
        path.write_text("unloaded bad row\n" + path.read_text())
        self.assertEqual(self.assess()["timing_coverage"], "NOT RUN")

    def test_lone_input_fails_coverage(self):
        path = self.root / "typ/summary.txt"
        path.write_text("undriven u0/A\n" + path.read_text())
        self.assertEqual(self.assess()["timing_coverage"], "FAIL")

    def test_well_formed_estimate_with_wrong_assignment(self):
        def swapped(source, target, nets):
            target.write_text(source.read_text().split("*D_NET")[0] +
                              "*D_NET *1 1\n*CONN\n*CAP\n1 a 1\n*END\n"
                              "*D_NET b 10\n*CONN\n*CAP\n1 b 10\n*END\n")
            return 2

        with mock.patch.object(estimate, "estimate_nets_pf", return_value={"a": 10, "b": 1}), \
             mock.patch.object(estimate, "rescale_spef", side_effect=swapped):
            spec = self.prepare_comparison(extra_net="*D_NET b 0.5\n*CONN\n*CAP\n1 b 0.5\n*END\n")
            self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_dummy_name_is_not_proof(self):
        folder = self.root / "typ"
        (folder / "annotation.rpt").write_text("Found 1 unannotated drivers.\n clkload1/Y\nFound 0 partially unannotated drivers.\n")
        self.assertEqual(self.assess()["timing_coverage"], "FAIL")
        path = folder / "summary.txt"
        path.write_text("unloaded clkload1/Y\n" + path.read_text())
        self.assertEqual(self.assess()["timing_coverage"], "PASS")

    def test_routed_pin_cannot_be_unloaded(self):
        spec = self.prepare_comparison()
        path = self.root / "min/summary.txt"
        path.write_text("unloaded u0/A\n" + path.read_text())
        self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_millisecond_slack(self):
        path = self.root / "min/summary.txt"
        path.write_text(path.read_text().replace("setup_ws_s 2e-09", "setup_ws_s 0.002"))
        checks = sta.assess_sta(Evidence(self.root, {"x": "0" * 64}), self.runs, "clk", 100, {"a"}, {"y_b"}, "test")
        self.assertIn("2000000.000 ns", next(c.message for c in checks if c.id == "timing_setup"))

    def test_no_path_sentinel_slack_is_not_run(self):
        for sentinel in ("1e+30", "-1e+30"):
            with self.subTest(sentinel=sentinel):
                path = self.root / "min/summary.txt"
                original = path.read_text()
                path.write_text(original.replace("setup_ws_s 2e-09", f"setup_ws_s {sentinel}"))
                checks = {c.id: c for c in sta.assess_sta(Evidence(self.root, {"x": "0" * 64}), self.runs, "clk", 100, {"a"}, {"y_b"}, "test")}
                self.assertEqual(checks["timing_setup"].status.value, "NOT RUN")
                path.write_text(original)

    def test_sdf_tokenizer_handles_real_opensta_constructs_and_rejects_defects(self):
        ev = Evidence(self.root, {"x": "0" * 64})
        corner = self.runs[0][0]
        sdf_path = self.root / "min/chip.sdf"

        # Valid OpenSTA SDF: spaced TIMESCALE, comments/parens in strings, hierarchical INSTANCE, posedge IOPATH, zero early + nonzero late, empty ()
        valid = (
            '// header comment with (unmatched paren\n'
            '(DELAYFILE\n'
            '  (SDFVERSION "3.0 (rev)")\n'
            '  /* block comment ( ) */\n'
            '  (TIMESCALE 1 ns)\n'
            '  (CELL (CELLTYPE "t") (INSTANCE))\n'
            '  (CELL (CELLTYPE "INV") (INSTANCE u_core/u0)\n'
            '    (DELAY (ABSOLUTE (IOPATH A Y () (0.0::0.3)))))\n'
            '  (CELL (CELLTYPE "DFF") (INSTANCE u_core/u1)\n'
            '    (DELAY (ABSOLUTE (IOPATH (posedge CK) Q (0.0::0.5) (0.0::0.4)))))\n'
            ')\n'
        )
        sdf_path.write_text(valid, encoding="utf-8")
        stats, err = sta._parse_sdf_stats(valid)
        self.assertIsNone(err)
        self.assertEqual(stats["instances"], 2)
        res = sta._sdf_check(ev, corner, self.root / "min", 2)
        self.assertEqual(res.status.value, "PASS", res.message)

        # Duplicate INSTANCE names must not satisfy timed_cells == 2
        dup = valid.replace("(INSTANCE u_core/u1)", "(INSTANCE u_core/u0)")
        sdf_path.write_text(dup, encoding="utf-8")
        res_dup = sta._sdf_check(ev, corner, self.root / "min", 2)
        self.assertEqual(res_dup.status.value, "FAIL", res_dup.message)
        self.assertIn("1 SDF instances for 2 timed cells", res_dup.message)

        # Zero timed cells must FAIL (never vacuously PASS)
        sdf_path.write_text(valid, encoding="utf-8")
        res_zero = sta._sdf_check(ev, corner, self.root / "min", 0)
        self.assertEqual(res_zero.status.value, "FAIL", res_zero.message)

        # All zero or empty IOPATH delays must FAIL with "no nonzero IOPATH delay"
        all_zero = valid.replace("0.3", "0.0").replace("0.5", "0.0").replace("0.4", "0.0")
        sdf_path.write_text(all_zero, encoding="utf-8")
        res_empty = sta._sdf_check(ev, corner, self.root / "min", 2)
        self.assertEqual(res_empty.status.value, "FAIL", res_empty.message)
        self.assertIn("no nonzero IOPATH delay", res_empty.message)

        # Unbalanced parens / unclosed string / unclosed comment -> NOT RUN
        for bad in (valid + ")", valid + '"unclosed', valid + "/* unclosed"):
            with self.subTest(bad=bad[-12:]):
                sdf_path.write_text(bad, encoding="utf-8")
                self.assertEqual(sta._sdf_check(ev, corner, self.root / "min", 2).status.value, "NOT RUN")

    def test_sta_stage_timeout_exceeds_sum_of_corners(self):
        project = types.SimpleNamespace(top="demo", clock=types.SimpleNamespace(port="clk", period_ns=100),
                                        resources=types.SimpleNamespace(timeout_seconds=900, seed=1, threads=1))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        spec = prepare_sta(self.root, self.root, project, chain)
        plan = json.loads((self.root / "plan.json").read_text())
        self.assertGreater(spec.timeout_s, len(plan["corners"]) * plan["timeout_s"])

    def test_unloaded_pin_is_specific(self):
        folder = self.root / "min"
        summary = folder / "summary.txt"
        summary.write_text("unloaded u1/Q\n" + summary.read_text())
        report = folder / "annotation.rpt"
        report.write_text("Found 1 unannotated drivers.\n u1/Q\nFound 0 partially unannotated drivers.\n")
        self.assertEqual(self.assess()["timing_coverage"], "PASS")
        report.write_text(report.read_text().replace("u1/Q", "u1/other"))
        self.assertEqual(self.assess()["timing_coverage"], "FAIL")

    def prepare_comparison(self, **options):
        project = types.SimpleNamespace(top="demo", clock=types.SimpleNamespace(port="clk", period_ns=100),
                                        resources=types.SimpleNamespace(timeout_seconds=60, seed=1, threads=1))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        rows = [{"corner": c.name, "returncode": 0, "timed_out": False} for c, _, _ in self.runs]
        (self.root / "sta-runs.json").write_text(json.dumps(rows))
        return prepare_sta(self.root, self.root, project, chain, **options)

    def test_comparison_on_qualified_profile(self):
        profile = types.SimpleNamespace(parasitics=types.SimpleNamespace(validated=True, evidence="demo"))
        for raw, expected in (("0.0125", "PASS"), ("0.00001", "FAIL")):
            with self.subTest(raw=raw):
                spec = self.prepare_comparison(profile=profile, raw=raw)
                found = {c.id: c for c in spec.assess(self.root, self.result, ()).checks}
                self.assertEqual(found["parasitic_validation"].status.value, expected)
                self.assertEqual(found["timing_setup"].status.value, "PASS")

    def test_unvalidated_raw_timing(self):
        spec = self.prepare_comparison(raw="0.3", scale="0.04")
        assessment = spec.assess(self.root, self.result, ())
        found = {c.id: c for c in assessment.checks}
        self.assertEqual(found["parasitic_validation"].status.value, "FAIL")
        self.assertIn("SCL-C1D-RCX-001", found["parasitic_validation"].message)
        self.assertIn("0.3 pF", found["parasitic_validation"].message)
        self.assertEqual(found["timing_setup"].status.value, "PASS")
        self.assertIn("unvalidated", found["timing_setup"].message)
        self.assertEqual(assessment.failure_kind, "design")
        self.assertEqual(found["sdf_max"].status.value, "PASS")

    def test_diagnostic_hashes(self):
        spec = self.prepare_comparison(raw="0.05", scale="0.001")
        assessment = spec.assess(self.root, self.result, ())
        found = {c.id: c for c in assessment.checks}
        self.assertEqual(assessment.failure_kind, "design")
        self.assertEqual(found["parasitic_validation"].status.value, "FAIL")
        self.assertEqual(found["timing_setup"].status.value, "PASS")
        self.assertIn("not an extraction", found["timing_setup"].message)
        plan = json.loads((self.root / "plan.json").read_text())
        for corner in plan["corners"]:
            self.assertEqual(len(corner["liberty"]), 2)
            self.assertEqual(Path(corner["spef"]).name, "core-estimated.spef")
        path = self.root / "core-estimated.spef"
        self.assertIn(path.name, {Path(a.path).name for a in found["parasitic_validation"].evidence})
        for name in ("core-estimated.spef", "core.spef", "parasitics.json", "routed.def",
                     *(lib for _, libs in scl_signoff.CORNERS for lib in libs)):
            with self.subTest(name=name):
                self.assertEqual(found["timing_setup"].input_hashes.get(name.replace(".", "_")),
                                 scl_signoff.sha256_file(self.root / name))
        path.write_text(path.read_text().replace("u0:A 5", "u0:A 5000"))
        self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_comparison_recomputed(self):
        choose = scl_signoff._choose_parasitics

        def forged(folder):
            record = choose(folder)
            record.update(plausible=True, spef="core.spef", raw_total_pf=record["estimate_total_pf"])
            (folder / "parasitics.json").write_text(json.dumps(record))
            return record

        with mock.patch.object(scl_signoff, "_choose_parasitics", side_effect=forged):
            spec = self.prepare_comparison(scale="0.001")
        self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_bad_rewrite_before_hashing(self):
        choose = scl_signoff._choose_parasitics

        def wrong_network(folder):
            record = choose(folder)
            path = folder / record["spef"]
            path.write_text(path.read_text().replace("u0:A 5", "u0:A 5000"))
            return record

        with mock.patch.object(scl_signoff, "_choose_parasitics", side_effect=wrong_network):
            spec = self.prepare_comparison(scale="0.001")
        self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_rescale_must_produce_claimed_nets(self):
        def unchanged(source, target, nets):
            target.write_bytes(source.read_bytes())
            return len(nets)

        with mock.patch.object(estimate, "rescale_spef", side_effect=unchanged):
            spec = self.prepare_comparison(scale="0.001")
            self.assertEqual(spec.assess(self.root, self.result, ()).failure_kind, "infrastructure")

    def test_prepared_inputs(self):
        project = types.SimpleNamespace(top="demo", clock=types.SimpleNamespace(port="clk", period_ns=100),
                                        resources=types.SimpleNamespace(timeout_seconds=60, seed=1, threads=1))
        chain = types.SimpleNamespace(tool=lambda _: types.SimpleNamespace(executable="standin"))
        spec = prepare_sta(self.root, self.root, project, chain)
        rows = [{"corner": c.name, "returncode": 0, "timed_out": False} for c, _, _ in self.runs]
        (self.root / "sta-runs.json").write_text(json.dumps(rows))

        def setup():
            return next(c.status.value for c in spec.assess(self.root, self.result, ()).checks if c.id == "timing_setup")

        self.assertEqual(setup(), "PASS")
        for name in ("core_min.lib", "pads_max.lib", "routed.v", "route.sdc", "routed.def", "core.spef",
                     "parasitics.json", "plan.json", "sta-runs.json"):
            path = self.root / name
            old = path.read_bytes()
            with self.subTest(name=name):
                path.write_text(json.dumps(rows[:-1]) if name == "sta-runs.json" else '{"corners":[]}')
                self.assertEqual(setup(), "NOT RUN")
            path.write_bytes(old)


TECH_LEF = """UNITS
  CAPACITANCE PICOFARADS 1 ;
END UNITS
LAYER poly
  TYPE MASTERSLICE ;
END poly
LAYER metal1
  TYPE ROUTING ;
  CAPACITANCE CPERSQDIST 0.0001 ;
  EDGECAPACITANCE 0.0002 ;
END metal1
LAYER metal2
  TYPE ROUTING ;
  CAPACITANCE CPERSQDIST 0.0002 ;
  EDGECAPACITANCE 0.0001 ;
END metal2
"""


class EstimateTests(unittest.TestCase):
    """Made-up layer values: the kit's never enter the tests."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "tech.lef").write_text(TECH_LEF)
        (self.tmp / "a.spef").write_text(SPEF)

    def test_estimate_from_length_and_layer(self):
        caps = estimate.lef_wire_capacitance(self.tmp / "tech.lef")
        self.assertEqual(caps, {"metal1": (0.0001, 0.0002), "metal2": (0.0002, 0.0001)})
        wire = types.SimpleNamespace(net="a", layer="metal1", box=(-1000, -1000, 101000, 1000))  # 100 um long, 2 um wide
        self.assertAlmostEqual(estimate.estimate_nets_pf([wire], caps)["a"], 100 * (2 * 0.0001 + 2 * 0.0002))
        with self.assertRaises(ValueError):
            estimate.estimate_nets_pf([types.SimpleNamespace(net="a", layer="metal3", box=(0, 0, 9, 1))], caps)

    def test_unusable_extraction_blocks_sta(self):
        (self.tmp / "routed.def").write_text(DEF)
        for raw in (SPEF.replace("*END", ""), SPEF.replace("0.0125", "0")):
            (self.tmp / "core.spef").write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                scl_signoff._choose_parasitics(self.tmp)
            self.assertFalse((self.tmp / "core-estimated.spef").exists())

    def test_unsupported_def_scale_blocks_estimate(self):
        (self.tmp / "routed.def").write_text(DEF.replace("MICRONS 1000", "MICRONS 2000"))
        (self.tmp / "core.spef").write_text(SPEF)
        with self.assertRaisesRegex(ValueError, "units"):
            scl_signoff._choose_parasitics(self.tmp)

    def test_total_cannot_hide_swapped_or_bad_nets(self):
        (self.tmp / "routed.def").write_text(DEF)
        for values, expected in (((1, 10), (10, 1)), ((1, 2), (2, 1)), ((100, 1, 1, 1), (100, 5, 5, 5)),
                                 ((100, 0, 0, 0), (100, 5, 5, 5))):
            raw = SPEF.split("*D_NET")[0] + "".join(
                f"*D_NET n{i} {value}\n*CONN\n*CAP\n1 n{i} {value}\n*END\n" for i, value in enumerate(values))
            (self.tmp / "core.spef").write_text(raw)
            nets = {f"n{i}": value for i, value in enumerate(expected)}
            with self.subTest(values=values), mock.patch.object(estimate, "estimate_nets_pf", return_value=nets):
                self.assertFalse(scl_signoff._choose_parasitics(self.tmp)["plausible"])

    def test_unit_errors_are_not_plausible(self):
        self.assertTrue(estimate.plausible(20.0, 27.0))
        for wrong in (0.0, None, 0.027, 27000.0, -5.0):
            self.assertFalse(estimate.plausible(wrong, 27.0), wrong)

    def test_rescaled_spef_carries_the_estimate(self):
        self.assertEqual(estimate.rescale_spef(self.tmp / "a.spef", self.tmp / "b.spef", {"a": 2.5}), 1)
        data = spef.read_spef(self.tmp / "b.spef")
        self.assertEqual(data["problems"], spef.read_spef(self.tmp / "a.spef")["problems"])
        self.assertAlmostEqual(spef.total_capacitance_pf(data), 2.5)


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

    def test_unloaded_driver_needs_no_parasitics(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "summary.txt").write_text("clocks 1\nclock clk 100\nunloaded u1/QB\ndone 1\n")
        self.assertEqual(sta.read_summary(folder)["unloaded"], {"u1/QB"})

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
        with self.assertRaises(ValueError):
            sta.sta_script("top", Path("/n\r.v"), Path("/c.sdc"), corner)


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
            (stage / "routed.def").write_text(DEF.replace("demo", "demo_core"))
            (stage / "rcx.rules").write_text("rules")
            (stage / "core.spef").write_text(SPEF.replace("demo", "demo_core"))
            spec = scl_signoff.extraction_stage(project, load_profile(), toolchain, run)
            assessment = spec.assess(stage, None, ())
            self.assertEqual([c.status.value for c in assessment.checks], ["PASS", "PASS", "PASS"])
            self.assertIsNone(assessment.failure_kind)
            self.assertAlmostEqual(json.loads((stage / "extraction-summary.json").read_text())["total_capacitance_pf"], 0.0125)
            self.assertIn("extract_parasitics -ext_model_file rcx.rules", scl_signoff.extraction_script())

    def test_sta_stage_fails_validation_by_profile_limitation_and_labels_timing(self):
        project, _ = self.stubs()
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            stage = run / "stages" / "sta"
            stage.mkdir(parents=True)
            exe = fake_sta(run)
            toolchain = types.SimpleNamespace(tool=lambda name: types.SimpleNamespace(executable=exe))
            spec = prepare_sta(run, stage, project, toolchain, raw="0.05", scale="0.001")
            import os
            old = os.getcwd()
            os.chdir(stage)
            try:
                code = runner.main(["plan.json"])
            finally:
                os.chdir(old)
            self.assertEqual(code, 0)
            result = CommandResult(("x",), str(stage), 0, False, False, None, "", "", "", 0.0)
            assessment = spec.assess(stage, result, ())
            found = {c.id: c for c in assessment.checks}
            self.assertEqual(found["parasitic_validation"].status.value, "FAIL")
            self.assertIn("SCL-C1D-RCX-001", found["parasitic_validation"].message)
            self.assertIn("0.05 pF", found["parasitic_validation"].message)
            self.assertEqual(found["timing_setup"].status.value, "PASS")
            self.assertIn("not credible", found["parasitic_validation"].message)
            self.assertIn("not an extraction", found["timing_setup"].message)
            self.assertEqual(assessment.failure_kind, "design")
            self.assertEqual(found["sdf_max"].status.value, "PASS")


if __name__ == "__main__":
    unittest.main()
