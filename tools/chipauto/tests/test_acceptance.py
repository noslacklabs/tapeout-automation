"""Acceptance projects: counter and PWM on both targets, and the deliberate defects that must be caught.

Without tools these check that every project loads, that the PWM RTL is the same on both targets and
that the SCL pad maps fit the frame. With Yosys and Icarus (CHIPAUTO_TEST_YOSYS,
CHIPAUTO_TEST_IVERILOG_BIN) they also elaborate the SCL designs against their pad maps and run every
project's testbench on the RTL, including a PWM with a planted bug that must FAIL. The physical
builds of the IHP projects run in CI; the SCL builds need the confidential kit.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import types
import unittest

from chipauto.config import load_project as load_scl
from chipauto.config.pads import load_pad_map, validate_pads
from chipauto.runner.execution import run_command, sha256_file
from chipauto.stages.design_model import load_design
from chipauto.targets.librelane.project import load_project as load_ll
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages.simulation import rtl_tests_stage

REPO = Path(__file__).resolve().parents[3]
PROJECTS = REPO / "projects"
IHP = ("counter-ihp", "pwm-ihp")
SCL = ("counter-scl", "pwm-scl")
PWM_RTL = ("prescaler.v", "pwm_core.v", "pwm_top.v")
YOSYS = os.environ.get("CHIPAUTO_TEST_YOSYS") or shutil.which("yosys")
ICARUS = os.environ.get("CHIPAUTO_TEST_IVERILOG_BIN")
HAVE_PROJECTS = all((PROJECTS / p / "chip.toml").is_file() for p in (*IHP, *SCL))


def _vvp(files: list[Path], tmp: Path) -> str:
    out = tmp / "sim.vvp"
    subprocess.run([str(Path(ICARUS) / "iverilog"), "-g2012", "-o", str(out), *map(str, files)], check=True,
                   capture_output=True, text=True)
    return subprocess.run([str(Path(ICARUS) / "vvp"), str(out)], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(HAVE_PROJECTS, "repository projects not present")
class ProjectTests(unittest.TestCase):
    def test_every_project_loads_with_its_target(self):
        for name in IHP:
            project = load_ll(PROJECTS / name / "chip.toml")
            self.assertTrue(project.rtl_tests and all(t.instance for t in project.rtl_tests), name)
        for name in SCL:
            project = load_scl(PROJECTS / name / "chip.toml")
            self.assertTrue(project.verification.rtl_tests, name)

    def test_the_pwm_is_the_same_rtl_on_both_targets(self):
        for f in PWM_RTL:
            self.assertEqual(sha256_file(PROJECTS / "pwm-ihp/rtl" / f), sha256_file(PROJECTS / "pwm-scl/rtl" / f), f)
        self.assertEqual(load_ll(PROJECTS / "pwm-ihp/chip.toml").top, load_scl(PROJECTS / "pwm-scl/chip.toml").top)

    def test_scl_pad_maps_pass_without_the_design(self):
        for name in SCL:
            rows = validate_pads(load_pad_map(PROJECTS / name / "pads.toml"), load_profile())
            self.assertEqual([(r.id, r.message) for r in rows if r.status.value == "FAIL"], [], name)


def _yosys_quote(path: Path) -> str:
    return json.dumps(path.as_posix())


@unittest.skipUnless(HAVE_PROJECTS and YOSYS, "set CHIPAUTO_TEST_YOSYS to elaborate the SCL designs")
class SclElaborationTests(unittest.TestCase):
    def test_pad_maps_match_the_elaborated_designs(self):
        # The S8 RTL is private and only present on its owner's machine.
        s8 = ("s8",) if (PROJECTS / "s8/rtl/s8.v").is_file() else ()
        for name in (*SCL, *s8):
            project = load_scl(PROJECTS / name / "chip.toml")
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "design.json"
                reads = "; ".join(f"read_verilog -sv {_yosys_quote(s)}" for s in project.sources)
                subprocess.run([YOSYS, "-q", "-p", f"{reads}; hierarchy -top {project.top}; proc; write_json {_yosys_quote(out)}"],
                               check=True, capture_output=True)
                design = load_design(json.loads(out.read_text()), project.top)
            rows = validate_pads(load_pad_map(project.pads), load_profile(), design)
            self.assertEqual([(r.id, r.message) for r in rows if r.status.value == "FAIL"], [], name)


@unittest.skipUnless(HAVE_PROJECTS and ICARUS, "set CHIPAUTO_TEST_IVERILOG_BIN to run the testbenches")
class RtlTestbenchTests(unittest.TestCase):
    def test_ihp_testbenches_pass_on_the_rtl(self):
        for name in IHP:
            project = load_ll(PROJECTS / name / "chip.toml")
            for test in project.rtl_tests:
                with tempfile.TemporaryDirectory() as tmp:
                    text = _vvp([*project.sources, test.testbench], Path(tmp))
                self.assertEqual((text.count("PASS:"), text.count("FAIL:")), (test.expected_passes, 0), f"{name}\n{text}")

    def test_scl_testbenches_pass_through_the_scl_rtl_stage(self):
        from chipauto.cli import snapshot_project
        tool = lambda n: types.SimpleNamespace(executable=Path(ICARUS) / n, sha256=sha256_file(Path(ICARUS) / n))
        for name in SCL:
            project = load_scl(PROJECTS / name / "chip.toml")
            with tempfile.TemporaryDirectory() as tmp:
                run = Path(tmp)
                (run / "resolved-project.json").write_text("{}")
                snapshot_project(project, run)
                spec = rtl_tests_stage(project, load_profile(), types.SimpleNamespace(tool=tool), run)
                stage = run / "stages" / "rtl_tests"
                stage.mkdir(parents=True)
                spec.prepare(stage)
                command = [c for c in spec.command if c != "-I"]  # the source tree stands in for the installed package
                result = run_command(command, stage, 600, {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                           "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
                self.assertTrue(result.succeeded, Path(result.stderr_log).read_text())
                check = spec.assess(stage, result, ()).checks[0]
                self.assertEqual(check.status.value, "PASS", f"{name}: {check.message}")

    def test_a_planted_pwm_bug_fails_the_testbench(self):
        """The defect the CI build also plants: duty 0 must keep the output low."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for f in PWM_RTL:
                shutil.copyfile(PROJECTS / "pwm-ihp/rtl" / f, tmp / f)
            core = tmp / "pwm_core.v"
            original = core.read_text()
            self.assertIn("(phase < duty)", original)
            core.write_text(original.replace("(phase < duty)", "(phase <= duty)"))
            text = _vvp([tmp / f for f in PWM_RTL] + [PROJECTS / "pwm-ihp/tb/pwm_tb.v"], tmp)
        self.assertGreaterEqual(text.count("FAIL:"), 1, text)


@unittest.skipUnless((REPO / "scripts/acceptance.py").is_file() and HAVE_PROJECTS, "repository scripts not present")
class AcceptanceScriptTests(unittest.TestCase):
    def test_planted_defects_change_exactly_what_they_claim(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("acceptance", REPO / "scripts/acceptance.py")
        acceptance = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(acceptance)
        with tempfile.TemporaryDirectory() as tmp:
            for pdk, process in acceptance.PROCESSES.items():
                bug = acceptance.planted_pwm_bug(Path(tmp), process)
                fast = acceptance.too_fast_counter(Path(tmp), process)
                self.assertIn("(phase <= duty)", (bug / "rtl/pwm_core.v").read_text())
                self.assertFalse((bug / "builds").exists())
                self.assertEqual(load_ll(fast / "chip.toml").clock.period_ns, 0.8)
                project = load_ll(bug / "chip.toml")
                self.assertEqual((project.name, project.pdk), (f"pwm-{process}", pdk))
                self.assertIn("timing_setup", acceptance.TOO_FAST[process])


if __name__ == "__main__":
    unittest.main()
