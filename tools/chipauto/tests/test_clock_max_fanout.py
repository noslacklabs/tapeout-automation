"""Tests for optional physical.clock_max_fanout on scl_c1d and rejection on librelane."""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from chipauto.config import ConfigError, load_project
from chipauto.config.pads import build_pad_plan, load_pad_map
from chipauto.runner.execution import sha256_file
from chipauto.targets.librelane.project import ProjectError as LibreLaneProjectError
from chipauto.targets.librelane.project import load_project as load_librelane_project
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages.constraints import build_constraints
from chipauto.targets.scl_c1d.stages.pnr import _pnr_tcl_script, pnr_stage
from chipauto.toolchain import Tool, Toolchain

from test_fanout_repair import buffer_library
from test_physical_flow import DUMMY_LEF


SCL_CHIP = """schema_version = 1
[project]
name = "fanout_demo"
top = "top"
sources = ["rtl/top.v"]
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "DEV_TOP"
mode = "development"
development_identifiers = true
[clock]
port = "clk"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 1.0
uncertainty_ns = 0.0
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [{ port = "rst", min_ns = 1.0, max_ns = 2.0 }]
outputs = [{ port = "out_a", min_ns = 1.0, max_ns = 3.0, load_pf = 10.0 }]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
required_checks = ["demo.behavior"]
"""

LL_CHIP = """schema_version = 1
[project]
name = "ll_demo"
top = "top"
sources = ["rtl/top.v"]
[technology]
id = "librelane"
pdk = "ihp-sg13g2"
mode = "development"
[clock]
port = "clk"
period_ns = 20.0
transition_ns = 0.1
uncertainty_ns = 0.1
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
input_transition_ns = 0.1
inputs = [{ port = "rst", min_ns = 0.1, max_ns = 1.0 }]
outputs = [{ port = "out_a", min_ns = 0.1, max_ns = 1.0, load_pf = 0.05 }]
[floorplan]
die_um = [100.0, 100.0]
target_density_pct = 50.0
[build]
root = "builds"
timeout_seconds = 60
[physical]
clock_max_fanout = 8
"""


class ClockMaxFanoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="chipauto fanout ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "rtl").mkdir()
        (self.root / "rtl/top.v").write_text("module top; endmodule\n", encoding="utf-8")
        (self.root / "pads.toml").write_text(
            'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n',
            encoding="utf-8",
        )
        self.chip = self.root / "chip.toml"
        self.profile = load_profile()

    def test_config_default_and_bounds(self) -> None:
        self.chip.write_text(SCL_CHIP, encoding="utf-8")
        self.assertIsNone(load_project(self.chip).physical.clock_max_fanout)

        for value in (2, 8, 100):
            with self.subTest(valid=value):
                self.chip.write_text(SCL_CHIP + f"[physical]\nclock_max_fanout = {value}\n", encoding="utf-8")
                self.assertEqual(load_project(self.chip).physical.clock_max_fanout, value)

        for raw in ("1", "0", "-4", "101", "true", "8.0", '"8"'):
            with self.subTest(invalid=raw):
                self.chip.write_text(SCL_CHIP + f"[physical]\nclock_max_fanout = {raw}\n", encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, "clock_max_fanout"):
                    load_project(self.chip)

    def test_pnr_tcl_reference_and_insertion_point(self) -> None:
        reference = (Path(__file__).parent / "data" / "scl_pnr_b7bc524.tcl").read_text(encoding="utf-8")
        self.assertEqual(_pnr_tcl_script("OS0000_core", "clk", self.profile), reference)
        self.assertEqual(_pnr_tcl_script("OS0000_core", "clk", self.profile, None), reference)

        with_bound = _pnr_tcl_script("OS0000_core", "clk", self.profile, 8)
        lines = with_bound.splitlines()
        cts_idx = next(i for i, line in enumerate(lines) if line.startswith("clock_tree_synthesis "))
        self.assertEqual(lines[cts_idx - 1], "set_max_fanout 8 [current_design]")

        for bad in (1, 101, True, 8.5):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "clock_max_fanout"):
                _pnr_tcl_script("OS0000_core", "clk", self.profile, bad)

    def test_pnr_stage_records_clock_max_fanout_and_writes_script(self) -> None:
        repo = Path(__file__).resolve().parents[3]
        project_dir = self.root / "s8"
        shutil.copytree(repo / "projects/s8", project_dir, ignore=shutil.ignore_patterns("builds", "rtl"))
        (project_dir / "rtl").mkdir()
        (project_dir / "rtl/s8.v").write_text("// stand-in\n", encoding="utf-8")
        base_project = load_project(project_dir / "chip.toml")
        plan = build_pad_plan(load_pad_map(base_project.pads), self.profile)
        ports: dict[str, dict] = {}
        for pad in plan["pads"]:
            if pad["kind"] != "signal":
                continue
            base = pad["port"].split("[")[0]
            ports.setdefault(base, {"direction": pad["direction"], "canonical_bits": []})
            ports[base]["canonical_bits"].append(pad["port"])
        for port in ports.values():
            port["canonical_bits"].sort()
            port["width"] = len(port["canonical_bits"])
        tool = self.root / "openroad"
        tool.write_text("synthetic", encoding="utf-8")
        toolchain = Toolchain(
            self.root / "toolchain.toml",
            (Tool("openroad", tool, ("-version",), "OpenROAD", sha256_file(tool)),),
            self.root,
            (),
            {},
            {},
        )

        def prepare(name: str, fanout: int | None) -> Path:
            project = replace(base_project, physical=replace(base_project.physical, clock_max_fanout=fanout))
            run = self.root / name
            run.mkdir()
            (run / "resolved-project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")
            (run / "pad-plan.json").write_text(json.dumps(plan), encoding="utf-8")
            stages = []
            for stage, files in {
                "technology": {
                    "tech.lef": "tech", "cells.lef": DUMMY_LEF, **{
                        f"{kind}_{corner}.lib": buffer_library(self.profile.synthesis.buffer_cell)
                        for kind in ("core", "pads") for corner in ("min", "typ", "max")},
                    "work/core.gds": "gds",
                    "technology.json": json.dumps({"pad_terminals_um": {
                        "OPAD04": [180.0, 184.0], "IPAD2D": [200.0, 203.0],
                        "IPAD3D": [210.0, 213.0], "IPAD30": [200.0, 203.0]}}),
                },
                "synthesis": {
                    "mapped.v": "mapped",
                    "impl.sdc": build_constraints(project, self.profile, plan, ports).text,
                },
            }.items():
                artifacts = []
                for relative, text in files.items():
                    path = run / "stages" / stage / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
                    artifacts.append({"path": str(path.relative_to(run)), "sha256": sha256_file(path)})
                stages.append({"id": stage, "status": "succeeded", "artifacts": artifacts})
            stages.append({"id": "configuration", "status": "succeeded", "artifacts": [
                {"path": "pad-plan.json", "sha256": sha256_file(run / "pad-plan.json")}]})
            (run / "execution.json").write_text(json.dumps({"stages": stages}), encoding="utf-8")
            output = run / "prepared"
            output.mkdir()
            pnr_stage(project, self.profile, toolchain, run).prepare(output)
            return output

        unset_dir = prepare("unset", None)
        set_dir = prepare("set8", 8)
        self.assertIsNone(json.loads((unset_dir / "pnr_config.json").read_text(encoding="utf-8"))["clock_max_fanout"])
        self.assertNotIn("set_max_fanout", (unset_dir / "pnr.tcl").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((set_dir / "pnr_config.json").read_text(encoding="utf-8"))["clock_max_fanout"], 8)
        self.assertIn("set_max_fanout 8 [current_design]\nclock_tree_synthesis ", (set_dir / "pnr.tcl").read_text(encoding="utf-8"))

    def test_librelane_rejects_clock_max_fanout(self) -> None:
        ll = self.root / "ll.toml"
        ll.write_text(LL_CHIP, encoding="utf-8")
        with self.assertRaisesRegex(LibreLaneProjectError, r"physical\.clock_max_fanout.*scl_c1d"):
            load_librelane_project(ll)


if __name__ == "__main__":
    unittest.main()
