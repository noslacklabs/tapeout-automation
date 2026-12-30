"""LibreLane target: project contract, toolchain gate and report interpretation.

A scripted stand-in for LibreLane writes a planned run tree, so these tests
need no PDK or EDA tools. Each defect must be positively detected as FAIL, and
each missing or broken report must leave its check NOT RUN (exit 2).
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

from chipauto.cli import main
from chipauto.runner.results import BuildResult, MINIMUM_REQUIRED_CHECKS, StageResult, StageStatus
from chipauto.targets import LIBRELANE, SCL_C1D, project_target, toolchain_target
from chipauto.targets.librelane.project import ProjectError, load_project

COMMIT_FILE = "commit.txt"

PROJECT = """
schema_version = 1
[project]
name = "t"
top = "counter"
sources = ["rtl/counter.v"]
[technology]
id = "librelane"
pdk = "ihp-sg13g2"
mode = "development"
[clock]
port = "tick"
period_ns = 20.0
transition_ns = 0.1
uncertainty_ns = 0.2
[reset]
port = "rst_n"
kind = "synchronous"
active = "low"
[io]
input_transition_ns = 0.2
inputs = [{ port = "rst_n", min_ns = 1.0, max_ns = 4.0 }, { port = "en", min_ns = 1.0, max_ns = 4.0 }]
outputs = [{ port = "count", width = 2, min_ns = 1.0, max_ns = 4.0, load_pf = 0.006 }]
[floorplan]
die_um = [100.0, 100.0]
target_density_pct = 50.0
[verification]
rtl_tests = [{ testbench = "tb/tb.v", expected_passes = 2, instance = "tb.dut" }]
[build]
root = "builds"
timeout_seconds = 120.0
"""

FAKE_LIBRELANE = r'''#!PYTHON
import json, os, sys
from pathlib import Path
here = Path(__file__).resolve().parent
mode = (here / "mode.txt").read_text().strip()
args = sys.argv[1:]
if args == ["--version"]:
    print("LibreLane v3.0.19"); sys.exit(0)
if mode == "crash":
    print("boom", file=sys.stderr); sys.exit(1)
config = json.loads(Path(args[-1]).read_text())
design = Path(args[args.index("--design-dir") + 1])
flow = design / "runs" / args[args.index("--run-tag") + 1]
final = flow / "final"
top = config["DESIGN_NAME"]
for d in ("gds", "def", "lef", "nl", "pnl", "spice", "sdc", "json_h", "spef/nom"):
    (final / d).mkdir(parents=True, exist_ok=True)
corners = ["nom_fast_1p32V_m40C", "nom_slow_1p08V_125C", "nom_typ_1p20V_25C"]
m = {"design__lint_error__count": 0, "design__lint_timing_construct__count": 0, "synthesis__check_error__count": 0,
     "design__instance_unmapped__count": 0, "design__inferred_latch__count": 0, "route__drc_errors": 0,
     "design__xor_difference__count": 0, "klayout__drc_error__count": 0, "magic__drc_error__count": 0,
     "design__lvs_error__count": 0, "design__lvs_unmatched_net__count": 0, "antenna__violating__nets": 0,
     "antenna__violating__pins": 0, "route__antenna_violation__count": 0, "design__power_grid_violation__count": 0,
     "timing__drv__floating__nets": 0, "timing__drv__floating__pins": 0}
for c in corners:
    m[f"timing__setup__ws__corner:{c}"] = 5.0; m[f"timing__hold__ws__corner:{c}"] = 0.3
    m[f"timing__setup_vio__count__corner:{c}"] = 0; m[f"timing__hold_vio__count__corner:{c}"] = 0
    for k in ("slew", "cap", "fanout"):
        m[f"design__max_{k}_violation__count__corner:{c}"] = 0
items = ""
if mode == "drc_marker":
    m["klayout__drc_error__count"] = 1; items = "<item><category>M1.a</category></item>"
if mode == "drc_count_mismatch":
    m["klayout__drc_error__count"] = 3
if mode == "setup_fail":
    m["timing__setup__ws__corner:nom_slow_1p08V_125C"] = -0.4; m["timing__setup_vio__count__corner:nom_slow_1p08V_125C"] = 2
if mode == "missing_metric":
    del m["route__drc_errors"]
if mode == "lvs_mismatch":
    m["design__lvs_unmatched_net__count"] = 1
(final / "metrics.json").write_text(json.dumps(m))
drc = flow / "60-klayout-drc" / "reports"; drc.mkdir(parents=True)
cats = "" if mode == "no_categories" else "".join(f"<category><name>M{i}.a</name></category>" for i in range(1, 4 if mode == "few_categories" else 174))
lyrdb = f"<report-database><top-cell>{top}</top-cell><categories>{cats}</categories><cells/><items>{items}</items></report-database>"
(drc / "drc.klayout.lyrdb").write_text("" if mode == "empty_lyrdb" else lyrdb)
lvs = flow / "61-netgen-lvs" / "reports"; lvs.mkdir(parents=True)
verdict = "Netlists do not match." if mode == "lvs_mismatch" else "Circuits match uniquely."
if mode != "no_lvs":
    (lvs / "lvs.netgen.rpt").write_text(f"Subcircuit summary\nFinal result: {verdict}\n")
sta = flow / "55-openroad-stapostpnr"
for c in corners:
    (sta / c).mkdir(parents=True)
    tail = "Warning: There is 1 unconstrained endpoint.\n" if mode == "unconstrained" and c == "nom_slow_1p08V_125C" else ""
    (sta / c / "checks.rpt").write_text("Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n"
        "====\ncheck_setup -verbose -unconstrained_endpoints -multiple_clock\n====\n" + tail)
sdc_in = Path(config["SIGNOFF_SDC_FILE"])
text = sdc_in.read_text()
if mode == "sdc_drop_output":
    text = "\n".join(l for l in text.splitlines() if "count[1]" not in l)
(final / "sdc" / f"{top}.sdc").write_text(text)
(flow / "resolved.json").write_text(json.dumps({"PNR_SDC_FILE": str(sdc_in), "SIGNOFF_SDC_FILE": str(sdc_in)}))
ports = {"tick": {"direction": "input", "bits": [2]}, "rst_n": {"direction": "input", "bits": [3]},
         "en": {"direction": "input", "bits": [4]}, "count": {"direction": "output", "bits": [5, 6]}}
if mode == "extra_port":
    ports["spare"] = {"direction": "output", "bits": [7]}
(final / "json_h" / f"{top}.h.json").write_text(json.dumps({"modules": {top: {"ports": ports}}}))
nets = ["tick", "en", "rst_n", "count[0]", "count[1]", "_00_"]
spef_nets = nets[:-1] if mode == "spef_missing_net" else nets
names = "".join(f"*{i + 1} {n}\n" for i, n in enumerate(spef_nets))
dnets = "".join(f"*D_NET *{i + 1} 0.01\n*CONN\n*END\n" for i in range(len(spef_nets)))
units = "*T_UNIT 1 NS\n*C_UNIT 1 PF\n*R_UNIT 1 OHM\n" + ("" if mode == "spef_no_lunit" else "*L_UNIT 1 HENRY\n")
spef = f'*SPEF "ieee 1481-1999"\n*DESIGN "{top}"\n{units}\n*NAME_MAP\n{names}\n*PORTS\n{dnets}'
if mode == "spef_truncated":
    spef = spef.rsplit("*END", 1)[0] + "*CONN\n"
(final / "spef" / "nom" / f"{top}.nom.spef").write_text(spef)
deflines = "".join(f"    - {n.replace('[', chr(92) + '[').replace(']', chr(92) + ']')} ( a b ) + USE SIGNAL\n      + ROUTED Metal2 ( 0 0 ) ( 10 * ) ;\n" for n in nets)
(final / "def" / f"{top}.def").write_text(f"DESIGN {top} ;\nNETS {len(nets)} ;\n{deflines}END NETS\nEND DESIGN\n")
for d, name in (("gds", f"{top}.gds"), ("lef", f"{top}.lef"), ("nl", f"{top}.nl.v"), ("pnl", f"{top}.pnl.v"), ("spice", f"{top}.spice")):
    if not (mode == "no_gds" and d == "gds"):
        (final / d / name).write_text("data\n")
'''


FAKE_STA = r'''#!PYTHON
import re, sys
from pathlib import Path
here = Path(__file__).resolve().parent
mode = (here / "mode.txt").read_text().strip()
if sys.argv[1:] == ["-version"]:
    print("3.1.0"); sys.exit(0)
if mode == "sta_crash":
    sys.exit(139)
script = Path(sys.argv[-1]).read_text()
corner = Path.cwd().name
slow = "slow" in corner
ports = {"tick": "input", "rst_n": "input", "en": "input", "count[0]": "output", "count[1]": "output"}
if mode == "extra_port":
    ports["spare"] = "output"
setup = -0.4e-9 if mode == "setup_fail" and slow else 5.0e-9
lines = ["clocks 1", "clock tick 20.000000", *(f"port {p} {d}" for p, d in ports.items()), "cells 9", "timed_cells 4",
         "endpoints 3", f"setup_ws_s {setup}", "hold_ws_s 3e-10", f"setup_vio {2 if setup < 0 else 0}", "hold_vio 0",
         "slew_vio 0", "cap_vio 0", f"fanout_vio {1 if mode == 'fanout_fail' else 0}", "done 1"]
Path("summary.txt").write_text("\n".join(lines) + "\n")
Path("check_setup.rpt").write_text("Warning: There is 1 unconstrained endpoint.\n" if mode == "unconstrained" and slow else "")
unannotated = 2 if mode == "unannotated" else 0
Path("annotation.rpt").write_text(f"Found {unannotated} unannotated drivers.\n" + "".join(f" _{i}_/X\n" for i in range(unannotated)) + "Found 0 partially unannotated drivers.\n")
Path("limits.rpt").write_text("")
delay = "0" if mode == "sdf_zero" else "0.12"
cells = "".join(f'(CELL (CELLTYPE "x") (INSTANCE u{i}) (DELAY (ABSOLUTE (IOPATH A Y ({delay}::{delay}) ({delay}::{delay})))))' for i in range(4))
Path("chip.sdf").write_text(f'(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns) (CELL (CELLTYPE "counter") (INSTANCE)) {cells})\n')
'''

FAKE_TOOL = "#!/bin/sh\necho \"{name} 1.0\"\n"
FAKE_IVERILOG = "#!/bin/sh\nargs=\"$*\"\nwhile [ $# -gt 0 ]; do if [ \"$1\" = -o ]; then shift; echo \"$args\" > \"$1\"; fi; shift; done\n"
FAKE_VVP = r"""#!/bin/sh
d=$(dirname "$0")
cat "$d/sim_output.txt"
mode=$(cat "$d/mode.txt")
if grep -q chipauto_helper "$2"; then
  delay=0
  if grep -q -- "-T" "$2" && [ "$mode" != "sdf_ignored" ]; then delay=300; fi
  echo "CHIPAUTO_PROBE changes=5 min_delay_ps=$delay"
fi
"""


POSIX_ONLY = unittest.skipIf(os.name == "nt", "uses POSIX shell stand-ins for EDA tools; the open toolchain is Linux-only")


def _exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class Fixture:
    def __init__(self, root: Path, mode: str = "clean", sim: str = "PASS: a\nPASS: b\n"):
        self.root = root
        project = root / "proj"
        (project / "rtl").mkdir(parents=True)
        (project / "tb").mkdir()
        (project / "rtl" / "counter.v").write_text("module counter; endmodule\n")
        (project / "tb" / "tb.v").write_text("module tb; endmodule\n")
        self.project = project / "chip.toml"
        self.project.write_text(PROJECT)
        bin_ = root / "bin"
        bin_.mkdir()
        _exe(bin_ / "librelane", FAKE_LIBRELANE.replace("PYTHON", sys.executable))
        (bin_ / "mode.txt").write_text(mode)
        for tool in ("yosys", "openroad", "magic", "netgen", "klayout", "verilator", "ruby"):
            _exe(bin_ / tool, FAKE_TOOL.format(name=tool))
        _exe(bin_ / "sta", FAKE_STA.replace("PYTHON", sys.executable))
        _exe(bin_ / "iverilog", FAKE_IVERILOG)
        _exe(bin_ / "vvp", FAKE_VVP)
        (bin_ / "sim_output.txt").write_text(sim)
        pdk = root / "pdk"
        (pdk / "ihp-sg13g2" / "libs.tech" / "librelane").mkdir(parents=True)
        (pdk / "ihp-sg13g2" / "libs.tech" / "librelane" / "config.tcl").write_text("# pdk\n")
        (pdk / "ihp-sg13g2" / "libs.ref" / "sg13g2_stdcell" / "verilog").mkdir(parents=True)
        (pdk / "ihp-sg13g2" / "libs.ref" / "sg13g2_stdcell" / "verilog" / "sg13g2_stdcell.v").write_text(
            "module c; specify\n ifnone (posedge CLK => (Q+:D)) = 0;\n endspecify endmodule\n")
        git = ["git", "-C", str(pdk), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "pdk"], check=True)
        commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        self.toolchain = root / "toolchain.toml"
        self.toolchain.write_text(textwrap.dedent(f"""
            schema_version = 1
            kind = "librelane"
            [librelane]
            executable = "{bin_ / 'librelane'}"
            version = "3.0.19"
            [pdk]
            root = "{pdk}"
            commit = "{commit}"
            [environment]
            path = ["{bin_}", "/usr/bin", "/bin"]
            [simulator]
            iverilog = "{bin_ / 'iverilog'}"
            vvp = "{bin_ / 'vvp'}"
        """))

    def build(self) -> tuple[int, dict]:
        code = main(["build", str(self.project), "--toolchain", str(self.toolchain)])
        runs = sorted((self.project.parent / "builds").glob("run-*"))
        return code, json.loads((runs[-1] / "result.json").read_text())


def checks(result: dict) -> dict[str, str]:
    return {c["id"]: c["status"] for s in result["stages"] for c in s["checks"]}


@POSIX_ONLY
class LibreLaneBuildTests(unittest.TestCase):
    def run_mode(self, mode: str, **kwargs) -> tuple[int, dict[str, str], dict]:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Fixture(Path(tmp), mode, **kwargs)
            code, result = fixture.build()
            return code, checks(result), result

    def test_clean_build_passes_every_required_check(self):
        code, found, result = self.run_mode("clean")
        self.assertEqual(code, 0, found)
        self.assertEqual(found["timing_crosscheck"], "PASS")
        self.assertEqual(result["automated_verification"], "PASS")
        self.assertFalse(result["signoff_ready"])
        self.assertEqual(found["parasitic_validation"], "MANUAL")
        self.assertTrue(result["signoff_blockers"])
        for check in result["required_checks"]:
            self.assertEqual(found[check], "PASS", check)

    def test_design_defects_fail_with_exit_1(self):
        for mode, check in (("drc_marker", "drc"), ("lvs_mismatch", "lvs"), ("setup_fail", "timing_setup"),
                            ("unconstrained", "timing_coverage"), ("extra_port", "timing_coverage"),
                            ("extra_port", "flow_constraints"), ("sdc_drop_output", "flow_constraints"),
                            ("spef_missing_net", "parasitic_coverage"), ("spef_no_lunit", "parasitic_units"),
                            ("unannotated", "timing_coverage"), ("sdf_zero", "sdf_max"), ("fanout_fail", "timing_limits")):
            with self.subTest(mode=mode):
                code, found, _ = self.run_mode(mode)
                self.assertEqual(found[check], "FAIL")
                self.assertEqual(code, 1)

    def test_sta_disagreement_with_librelane_is_a_warning(self):
        code, found, _ = self.run_mode("setup_fail")
        self.assertEqual(found["timing_crosscheck"], "PASS")  # both report the same violation
        self.assertEqual(code, 1)

    def test_sdf_that_changes_nothing_fails_the_probe(self):
        code, found, _ = self.run_mode("sdf_ignored")
        self.assertEqual((code, found["sdf_annotation_probe"], found["routed_tests"]), (1, "FAIL", "PASS"))

    def test_failing_rtl_test_is_a_design_failure(self):
        code, found, _ = self.run_mode("clean", sim="PASS: a\nFAIL: b\n")
        self.assertEqual((code, found["rtl_tests"], found["routed_tests"]), (1, "FAIL", "FAIL"))

    def test_wrong_number_of_rtl_passes_fails(self):
        code, found, _ = self.run_mode("clean", sim="PASS: a\n")
        self.assertEqual((code, found["rtl_tests"]), (1, "FAIL"))

    def test_broken_or_missing_evidence_is_not_run(self):
        for mode, check in (("empty_lyrdb", "drc"), ("no_categories", "drc"), ("few_categories", "drc"), ("drc_count_mismatch", "drc"),
                            ("no_lvs", "lvs"), ("missing_metric", "routing"), ("spef_truncated", "parasitic_artifact"),
                            ("crash", "lvs"), ("sta_crash", "timing_setup"), ("sta_crash", "sdf_typ")):
            with self.subTest(mode=mode):
                code, found, _ = self.run_mode(mode)
                self.assertEqual(found[check], "NOT RUN")
                self.assertEqual(code, 2)

    def test_a_fill_step_that_did_nothing_is_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Fixture(Path(tmp))              # the stand-in flow has no fill step
            fixture.project.write_text(PROJECT.replace("target_density_pct = 50.0", "target_density_pct = 50.0\nfill = true"))
            code, result = fixture.build()
        found = checks(result)
        self.assertEqual((code, found["fill"], found["density"], found["drc"]), (2, "NOT RUN", "NOT RUN", "PASS"))
        self.assertIn("fill", result["required_checks"])
        self.assertTrue(any(b.startswith("fill: ") for b in result["signoff_blockers"]))

    def test_empty_test_output_is_not_run(self):
        code, found, _ = self.run_mode("clean", sim="hello\n")
        self.assertEqual((code, found["rtl_tests"]), (2, "NOT RUN"))

    def test_missing_artifact_blocks_exit_0(self):
        code, found, _ = self.run_mode("no_gds")
        self.assertEqual(code, 2)

    def test_toolchain_drift_blocks_the_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Fixture(Path(tmp))
            (fixture.root / "pdk" / "ihp-sg13g2" / "libs.tech" / "librelane" / "config.tcl").write_text("# edited\n")
            code, result = fixture.build()
            self.assertEqual(code, 2)
            self.assertEqual(checks(result)["toolchain"], "NOT RUN")
            self.assertEqual({s["id"]: s["status"] for s in result["stages"]}["librelane"], "blocked")

    def test_validate_runs_only_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Fixture(Path(tmp), "crash")
            code = main(["validate", str(fixture.project), "--toolchain", str(fixture.toolchain)])
            self.assertEqual(code, 0)
            self.assertEqual(main(["validate", str(fixture.project), "--structure-only"]), 0)

    def test_runs_are_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Fixture(Path(tmp))
            fixture.build()
            fixture.build()
            self.assertEqual(len(list((fixture.project.parent / "builds").glob("run-*"))), 2)


class LibreLaneProjectTests(unittest.TestCase):
    def write(self, text: str) -> Path:
        tmp = Path(tempfile.mkdtemp())
        (tmp / "rtl").mkdir()
        (tmp / "tb").mkdir()
        (tmp / "rtl" / "counter.v").write_text("")
        (tmp / "tb" / "tb.v").write_text("")
        (tmp / "chip.toml").write_text(text)
        return tmp / "chip.toml"

    def test_targets_are_detected(self):
        self.assertEqual(project_target(self.write(PROJECT)), LIBRELANE)
        s8 = Path(__file__).resolve().parents[3] / "projects" / "s8" / "chip.toml"
        self.assertEqual(project_target(s8), SCL_C1D)
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as handle:
            handle.write("schema_version = 1\n")
        self.assertEqual(toolchain_target(Path(handle.name)), SCL_C1D)

    def test_sdc_constrains_every_declared_bit(self):
        sdc = load_project(self.write(PROJECT)).sdc()
        for bit in ("rst_n", "en"):
            self.assertIn(f"set_input_delay -max 4 -clock [get_clocks {{tick}}] [get_ports {{{bit}}}]", sdc)
        for bit in ("count[0]", "count[1]"):
            self.assertIn(f"set_output_delay -min 1 -clock [get_clocks {{tick}}] [get_ports {{{bit}}}]", sdc)
            self.assertIn(f"set_load 0.006 [get_ports {{{bit}}}]", sdc)
        self.assertIn("create_clock -name tick -period 20", sdc)

    def test_config_keeps_checkers_reporting(self):
        config = load_project(self.write(PROJECT)).librelane_config(("/x.v",), "/x.sdc")
        self.assertFalse(config["ERROR_ON_KLAYOUT_DRC"])
        self.assertEqual(config["SETUP_VIOLATION_CORNERS"], [""])
        self.assertEqual(config["PNR_SDC_FILE"], config["SIGNOFF_SDC_FILE"])

    def test_rejections(self):
        cases = {
            "override silences a check": PROJECT + "[librelane]\nRUN_KLAYOUT_DRC = false\n",
            "override sets a constraint": PROJECT + "[librelane]\nCLOCK_PERIOD = 5\n",
            "override outside prefixes": PROJECT + "[librelane]\nMAGIC_EXT_USE_GDS = true\n",
            "reset not constrained": PROJECT.replace('{ port = "rst_n", min_ns = 1.0, max_ns = 4.0 }, ', ""),
            "clock in io": PROJECT.replace('port = "en"', 'port = "tick"'),
            "both floorplan sizes": PROJECT.replace("target_density_pct = 50.0", "target_density_pct = 50.0\ncore_utilization_pct = 40"),
            "unknown pdk": PROJECT.replace('"ihp-sg13g2"', '"xfab"'),
            "unknown key": PROJECT.replace("[build]", "[build]\nfast = true"),
            "min above max": PROJECT.replace("min_ns = 1.0, max_ns = 4.0 }]", "min_ns = 5.0, max_ns = 4.0 }]"),
            "source escapes project": PROJECT.replace('"rtl/counter.v"', '"../counter.v"'),
        }
        for name, text in cases.items():
            with self.subTest(name):
                with self.assertRaises(ProjectError):
                    load_project(self.write(text))

    def test_tunable_override_is_passed_through(self):
        config = load_project(self.write(PROJECT + "[librelane]\nGRT_ADJUSTMENT = 0.2\n")).librelane_config(("/x.v",), "/x.sdc")
        self.assertEqual(config["GRT_ADJUSTMENT"], 0.2)

    def test_fill_is_off_unless_asked_for(self):
        config = load_project(self.write(PROJECT)).librelane_config(("/x.v",), "/x.sdc")
        self.assertFalse({"meta", "KLAYOUT_FILLER_SCRIPT", "MAGIC_EXT_USE_GDS"} & config.keys())

    def test_fill_adds_the_step_of_the_process(self):
        filled = PROJECT.replace("target_density_pct = 50.0", "target_density_pct = 50.0\nfill = true")
        for pdk, script in (("ihp-sg13g2", "fill_ihp.py"), ("sky130A", "fill_pdk.py"), ("gf180mcuD", "fill_pdk.py")):
            with self.subTest(pdk):
                config = load_project(self.write(filled.replace('pdk = "ihp-sg13g2"', f'pdk = "{pdk}"'))).librelane_config(("/x.v",), "/x.sdc")
                self.assertEqual(config["meta"]["substituting_steps"], {"+Checker.XOR": "KLayout.Filler"})
                self.assertTrue(config["MAGIC_EXT_USE_GDS"])
                self.assertEqual(Path(config["KLAYOUT_FILLER_SCRIPT"]).name, script)
                self.assertTrue(Path(config["KLAYOUT_FILLER_SCRIPT"]).is_file())
                self.assertEqual(config.get("KLAYOUT_FILLER_DEFINES"), None if script == "fill_ihp.py" else {"pdk": pdk})
                self.assertEqual(config.get("KLAYOUT_DRC_DEFINES", {}).get("dummy"), "true" if pdk == "gf180mcuD" else None)
        with self.assertRaises(ProjectError):
            load_project(self.write(filled.replace("fill = true", 'fill = "yes"')))


class TargetMinimumTests(unittest.TestCase):
    def test_librelane_minimum_is_unique_and_covers_signoff(self):
        from chipauto.targets.librelane.checks import REQUIRED_CHECKS
        self.assertEqual(len(set(REQUIRED_CHECKS)), len(REQUIRED_CHECKS))
        for check in ("timing_coverage", "flow_constraints", "routed_tests", "sdf_annotation_probe", "sdf_max"):
            self.assertIn(check, REQUIRED_CHECKS)

    def test_scl_minimum_is_unchanged_by_default(self):
        result = BuildResult((StageResult("snapshot", StageStatus.SUCCEEDED),))
        self.assertEqual(result.required_checks[:len(MINIMUM_REQUIRED_CHECKS)], MINIMUM_REQUIRED_CHECKS)

    def test_target_minimum_cannot_be_empty(self):
        with self.assertRaises(ValueError):
            BuildResult((StageResult("snapshot", StageStatus.SUCCEEDED),), minimum_checks=())



class UnannotatedDriverTests(unittest.TestCase):
    def test_cts_dummy_loads_are_not_missing_parasitics(self):
        # Found by the guided-flow test: a one-module PWM got a clkload0 cell whose output drives nothing.
        from chipauto.signoff.sta import unannotated_drivers as _unannotated
        self.assertEqual(_unannotated("Found 1 unannotated drivers.\n clkload0/Y\nFound 0 partially unannotated drivers.\n"), [])
        self.assertEqual(_unannotated("Found 0 unannotated drivers.\nFound 1 partially unannotated drivers.\n clkload0/Y\n"), ["clkload0/Y"])
        self.assertEqual(_unannotated("Found 2 unannotated drivers.\n clkload3/Y\n _12_/X\nFound 0 partially unannotated drivers.\n"), ["_12_/X"])
        self.assertIsNone(_unannotated("Found 2 unannotated drivers.\n clkload3/Y\n"))
        self.assertIsNone(_unannotated("no section"))


class ParameterizedLibreLaneTests(unittest.TestCase):
    def _make_project(self, root: Path, *, parameters: str = "{ WIDTH = 8 }", instance: str | None = "tb.dut"):
        (root / "rtl").mkdir(parents=True, exist_ok=True)
        (root / "tb").mkdir(parents=True, exist_ok=True)
        (root / "rtl" / "counter.v").write_text(
            "module counter #(parameter WIDTH = 4) (input tick, input rst_n, input en, output [WIDTH-1:0] count);\n"
            "  assign count = {WIDTH{en}};\nendmodule\n",
            encoding="utf-8",
        )
        (root / "tb" / "tb.v").write_text("module tb; endmodule\n", encoding="utf-8")
        text = PROJECT.replace(
            'sources = ["rtl/counter.v"]',
            f'sources = ["rtl/counter.v"]\nparameters = {parameters}',
        ).replace("width = 2", "width = 8")
        if instance is None:
            text = text.replace(', instance = "tb.dut"', "")
        (root / "chip.toml").write_text(text, encoding="utf-8")
        return load_project(root / "chip.toml")

    def _snapshot(self, project, run: Path):
        mapping = {}
        for src in project.dependencies:
            dst = run / "inputs" / "project" / src.relative_to(project.directory)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            mapping[src] = dst
        return mapping

    def _fake_toolchain(self, root: Path):
        import types
        return types.SimpleNamespace(simulators={"iverilog": root / "iverilog", "vvp": root / "vvp"})

    def test_parameters_require_testbench_instance(self):
        from unittest import mock
        from chipauto.targets.librelane.build import _rtl_tests_stage
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir, run = root / "proj", root / "run"
            run.mkdir()
            project = self._make_project(proj_dir, instance=None)
            mapping = self._snapshot(project, run)
            with mock.patch("chipauto.targets.librelane.build.sim.run_case") as run_case:
                stage = _rtl_tests_stage(run, project, self._fake_toolchain(root), mapping, {"p": "0" * 64})
            run_case.assert_not_called()
            self.assertEqual(stage.status, StageStatus.FAILED)
            self.assertEqual(stage.failure_kind, "infrastructure")
            self.assertEqual(stage.checks[0].status.value, "NOT RUN")
            self.assertIn("instance", stage.checks[0].message)

    def test_parameters_wrap_sources_and_verify_log_records(self):
        from unittest import mock
        from chipauto.targets.librelane.build import _rtl_tests_stage
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir, run = root / "proj", root / "run"
            run.mkdir()
            project = self._make_project(proj_dir)
            mapping = self._snapshot(project, run)
            orig_bytes = mapping[project.sources[0]].read_bytes()
            calls = []

            def fake_run(log_text: str):
                def _inner(stage_dir, label, iverilog, vvp, files, tops, *args, **kwargs):
                    calls.append((files, tops))
                    log = stage_dir / f"{label}.log"
                    log.write_text(log_text, encoding="utf-8")
                    return {"label": label, "passes": 2, "fails": 0, "log": log}
                return _inner

            with mock.patch("chipauto.targets.librelane.build.sim.run_case", side_effect=fake_run("PASS: a\nPASS: b\n")):
                bad = _rtl_tests_stage(run, project, self._fake_toolchain(root), mapping, {"p": "0" * 64})
            self.assertEqual(bad.status, StageStatus.FAILED)
            self.assertEqual(bad.failure_kind, "infrastructure")
            self.assertEqual(bad.checks[0].status.value, "NOT RUN")
            self.assertEqual(mapping[project.sources[0]].read_bytes(), orig_bytes)
            files, tops = calls[0]
            self.assertEqual(tops, ["tb"])
            self.assertTrue(any(Path(f).name.endswith(".chipauto_impl.v") for f in files))
            self.assertTrue(any(Path(f).name.endswith("_wrapper.v") for f in files))

            run2 = root / "run2"
            run2.mkdir()
            mapping2 = self._snapshot(project, run2)
            ok_log = (
                "CHIPAUTO_PARAM OK WIDTH\n"
                "CHIPAUTO_PARAM_PORT OK tick\nCHIPAUTO_PARAM_PORT OK rst_n\n"
                "CHIPAUTO_PARAM_PORT OK en\nCHIPAUTO_PARAM_PORT OK count\n"
                "PASS: a\nPASS: b\n"
            )
            with mock.patch("chipauto.targets.librelane.build.sim.run_case", side_effect=fake_run(ok_log)):
                good = _rtl_tests_stage(run2, project, self._fake_toolchain(root), mapping2, {"p": "0" * 64})
            self.assertEqual(good.status, StageStatus.SUCCEEDED, good.checks[0].message)
            self.assertEqual(good.checks[0].status.value, "PASS")

    def test_empty_parameters_keeps_snapshot_sources_and_empty_tops(self):
        from unittest import mock
        from chipauto.targets.librelane.build import _rtl_tests_stage
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir, run = root / "proj", root / "run"
            run.mkdir()
            project = self._make_project(proj_dir, parameters="{}")
            mapping = self._snapshot(project, run)
            calls = []

            def fake_run(stage_dir, label, iverilog, vvp, files, tops, *args, **kwargs):
                calls.append((files, tops))
                log = stage_dir / f"{label}.log"
                log.write_text("PASS: a\nPASS: b\n", encoding="utf-8")
                return {"label": label, "passes": 2, "fails": 0, "log": log}

            with mock.patch("chipauto.targets.librelane.build.sim.run_case", side_effect=fake_run):
                stage = _rtl_tests_stage(run, project, self._fake_toolchain(root), mapping, {"p": "0" * 64})
            self.assertEqual(stage.status, StageStatus.SUCCEEDED)
            self.assertEqual(calls[0][1], [])
            self.assertEqual(calls[0][0], [mapping[project.sources[0]], mapping[project.rtl_tests[0].testbench]])


class RoutedInputTests(unittest.TestCase):
    def test_unreadable_cell_models_are_not_run(self):
        from types import SimpleNamespace as NS
        from chipauto.targets.librelane import build
        from chipauto.targets.librelane.pdks import PROCESSES
        process = PROCESSES["ihp-sg13g2"]
        pdk = process.pdk
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            models = run / "pdk" / pdk / "libs.ref" / "lib" / "verilog" / process.models[0]
            netlist = run / "flow" / "final" / "nl" / "top.nl.v"
            sdfs = [run / "stages" / "signoff" / c.name / "chip.sdf" for c in process.primary]
            for path in (models, netlist, *sdfs):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("(DELAYFILE)\n", encoding="utf-8")
            models.write_text("specify ifnone (posedge C => (Q +: D)) = (0, 0)\n", encoding="utf-8")
            project = NS(pdk=pdk, process=process, scl="lib", top="top", rtl_tests=(NS(instance="tb.dut", top="tb"),))
            result = build._routed_tests_stage(run, project, NS(pdk_root=run / "pdk"), StageResult("signoff", StageStatus.SUCCEEDED),
                                               run / "flow", {}, {})
        self.assertEqual((result.status, result.failure_kind), (StageStatus.FAILED, "infrastructure"))
        self.assertEqual({c.status.value for c in result.checks}, {"NOT RUN"})
        self.assertIn("cannot be read", result.error)


class StageContractRegressionTests(unittest.TestCase):
    def test_envelope_rejects_duplicate_ids_and_paths(self):
        from chipauto.stages.envelope import StageEnvelope
        h = "a" * 64
        base = dict(
            stage_id="s",
            adapter={"id": "a", "version": "1"},
            inputs=({"id": "x", "path": "in/a.v", "sha256": h, "bytes": 1},),
            tools=({"id": "t", "executable_sha256": h, "version_evidence": "doc.json"},),
            configuration_sha256=h,
            seed=1,
            threads=1,
            outputs=({"id": "o", "path": "out.json", "validator": "v1"},),
        )
        cases = {
            "dup input id": {**base, "inputs": (base["inputs"][0], {"id": "x", "path": "in/b.v", "sha256": h, "bytes": 1})},
            "dup input path": {**base, "inputs": (base["inputs"][0], {"id": "y", "path": "./in/a.v", "sha256": h, "bytes": 1})},
            "dup tool id": {**base, "tools": (base["tools"][0], base["tools"][0])},
            "dup output id": {**base, "outputs": (base["outputs"][0], {"id": "o", "path": "b.json", "validator": "v1"})},
            "dup output path": {**base, "outputs": (base["outputs"][0], {"id": "o2", "path": "./out.json", "validator": "v1"})},
        }
        for label, kwargs in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                StageEnvelope(**kwargs)

    def test_map_src_uses_exact_path_only(self):
        from chipauto.stages.design_model import map_src
        self.assertEqual(
            map_src("undeclared/dut.v:12", {"dut.v": "/proj/declared/dut.v"}),
            "undeclared/dut.v:12",
        )
        self.assertEqual(
            map_src("work/src/0000_dut.v:12", {"work/src/0000_dut.v": "/proj/declared/dut.v"}),
            "/proj/declared/dut.v:12",
        )

    def test_elaboration_classifies_os_error_as_infrastructure_and_uses_posix_paths(self):
        import dataclasses
        from chipauto.cli import snapshot_project
        from chipauto.config import load_project as load_scl
        from chipauto.runner.execution import StageSpec, atomic_write_json, execute_stages, sha256_file
        from chipauto.stages.elaboration import elaboration_stage
        from chipauto.toolchain import Tool, Toolchain
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = Path(tmp) / "proj"
            proj_dir.mkdir()
            (proj_dir / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
            (proj_dir / "pads.toml").write_text("qualification = 'NOT RUN'\n", encoding="utf-8")
            (proj_dir / "chip.toml").write_text(
                'schema_version = 1\n[project]\nname = "t"\ntop = "top"\nsources = ["top.v"]\n'
                '[technology]\nid = "scl_c1d"\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n'
                'top_cell = "OS0000"\nmode = "development"\ndevelopment_identifiers = true\n'
                '[clock]\nport = "clk"\nperiod_ns = 100.0\nwaveform_ns = [0.0, 50.0]\n'
                'transition_ns = 2.5\nuncertainty_ns = 0.0\n'
                '[reset]\nport = "rst"\nkind = "synchronous"\nactive = "high"\n'
                '[io]\ncorners = ["min", "typ", "max"]\n'
                'inputs = [{ port = "rst", min_ns = 0.0, max_ns = 0.0 }]\n'
                'outputs = [{ port = "out1", min_ns = 0.0, max_ns = 0.0, load_pf = 30.0 }]\n'
                '[pads]\nmapping = "pads.toml"\n'
                '[build]\nroot = "builds"\nseed = 1\nthreads = 1\ntimeout_seconds = 30\n'
                '[verification]\nrequired_checks = []\n',
                encoding="utf-8",
            )
            project = load_scl(proj_dir / "chip.toml")
            dummy = proj_dir / "yosys.py"
            dummy.write_text("pass\n", encoding="utf-8")
            tc = Toolchain(proj_dir / "tc.toml", (Tool("yosys", dummy, ("-V",), "Yosys", sha256_file(dummy)),), proj_dir, (), {}, {})
            run_dir = proj_dir / "builds" / "run1"
            run_dir.mkdir(parents=True)
            snapshot_project(project, run_dir)
            atomic_write_json(run_dir / "doctor/doctor.json", {"exit_code": 0})
            spec = elaboration_stage(project, tc, run_dir)
            fake_script = (
                "from pathlib import Path; import sys; "
                "Path('elab.log').write_text('ERROR: Out of memory\\n'); sys.exit(1)"
            )
            res = execute_stages(run_dir, [dataclasses.replace(spec, command=(sys.executable, "-c", fake_script))]).stages[0]
            self.assertEqual(res.status, StageStatus.FAILED)
            self.assertEqual(res.failure_kind, "infrastructure")
            self.assertEqual(res.checks[0].status.value, "NOT RUN")
            self.assertEqual(res.artifacts[0].path, "stages/elaboration/elab.log")

    def test_netlist_checks_missing_top_and_tie_cell_other_pin(self):
        from chipauto.stages.netlist_checks import check_mapped_netlist
        missing = {r.id: r.status.value for r in check_mapped_netlist({"modules": {}}, "top", {"INVR01"}, set(), "clk")}
        self.assertEqual(missing["netlist.top"], "FAIL")
        for row_id in ("netlist.primitives", "netlist.allowed_cells", "netlist.sequential_clock", "netlist.constants"):
            self.assertEqual(missing[row_id], "NOT RUN")
        tie_data = {
            "modules": {
                "top": {
                    "ports": {"clk": {"direction": "input", "bits": [2]}},
                    "cells": {
                        "u_tie": {"type": "VDDCON", "connections": {"TIEHI": [3], "BAD": ["0"]}},
                        "u_ok": {"type": "VSSCON", "connections": {"TIELO": ["0"]}},
                    },
                }
            }
        }
        rows = {r.id: r for r in check_mapped_netlist(tie_data, "top", {"VDDCON", "VSSCON"}, set(), "clk")}
        self.assertEqual(rows["netlist.constants"].status.value, "FAIL")
        self.assertIn("BAD", rows["netlist.constants"].message)
        self.assertNotIn("TIELO", rows["netlist.constants"].message)


if __name__ == "__main__":
    unittest.main()
