"""Synthetic milestone 5 deliberate-defect tests (no PDK, no EDA tools).

Fills gaps not yet covered by main's test modules across pad mapping,
unused-slot handling, reset/clock structure, testbench assessment, timing
constraints, unclocked sequential elements, I/O constraints, missing tools,
truncated reports, and missing SDF annotation.
"""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import dataclasses
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from chipauto import cli
from chipauto.config import ConfigError, load_project
from chipauto.config.pads import PadError, load_pad_map
from chipauto.runner.execution import CommandResult, execute_stages, sha256_file
from chipauto.runner.results import Artifact, CheckStatus, StageResult, StageStatus
from chipauto.signoff import sim, sta
from chipauto.signoff.evidence import Evidence
from chipauto.stages.design_model import Design, PortInfo
from chipauto.stages.elaboration import elaboration_stage
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages.drc import drc_stage
from chipauto.targets.scl_c1d.stages.presubmit import presubmit_stage
from chipauto.toolchain import PdkFile, Tool, Toolchain
from chipauto.validation import validate_project_configuration


FAKE_TOOL = """import json, os, sys
plan = json.loads(open(os.environ["CHIPAUTO_FAKE_TOOL_PLAN"], encoding="utf-8").read())
for name, text in plan.get("files", {}).items():
    with open(name, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)
print(plan.get("stdout", ""))
sys.exit(plan.get("exit", 0))
"""

PROJECT_TOML = """schema_version = 1
[project]
name = "defect_chip"
top = "defect_top"
sources = ["rtl.v"]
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
transition_ns = 2.5
uncertainty_ns = 0.0
[reset]
port = "rst"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [
    { port = "rst", min_ns = 1.0, max_ns = 3.0 },
    { port = "d_in", min_ns = 1.0, max_ns = 3.0 },
    { port = "p6", min_ns = 1.0, max_ns = 3.0 },
    { port = "p10", min_ns = 1.0, max_ns = 3.0 },
    { port = "p12", min_ns = 1.0, max_ns = 3.0 }
]
outputs = [
    { port = "q_out", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 },
    { port = "p3", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 },
    { port = "p5", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 },
    { port = "p7", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 },
    { port = "p9", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 },
    { port = "p11", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }
]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
required_checks = ["defect.behavior"]
"""

PADS_TOML = """schema_version = 1
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
slot = [
    { slot = 1, port = "q_out", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 2, port = "rst", pad_cell = "IPAD2D", driver = "none" },
    { slot = 3, port = "p3", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 4, port = "clk", pad_cell = "IPAD30", driver = "none" },
    { slot = 5, port = "p5", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 6, port = "p6", pad_cell = "IPAD3D", driver = "none" },
    { slot = 7, port = "p7", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 8, port = "d_in", pad_cell = "IPAD2D", driver = "none" },
    { slot = 9, port = "p9", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 10, port = "p10", pad_cell = "IPAD2D", driver = "none" },
    { slot = 11, port = "p11", pad_cell = "OPAD04", driver = "INVR04" },
    { slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }
]
"""

FULL_PORTS = {
    "clk": "input", "rst": "input", "d_in": "input", "p6": "input", "p10": "input", "p12": "input",
    "q_out": "output", "p3": "output", "p5": "output", "p7": "output", "p9": "output", "p11": "output",
}


def make_design(port_dirs: dict[str, str]) -> Design:
    ports = {
        name: PortInfo(name=name, direction=direction, width=1, offset=0, upto=False, signed=False,
                       bits=(idx,), canonical_bits=(name,))
        for idx, (name, direction) in enumerate(port_dirs.items())
    }
    return Design(top="defect_top", top_present=True, ports=ports, cells={}, netnames_with_init=())


def write_fake_tool(path: Path, name: str, script: str = FAKE_TOOL) -> Tool:
    exe = path / f"{name}.py"
    exe.write_text(script, encoding="utf-8")
    return Tool(name, exe, (), name, sha256_file(exe))


def write_sta_corner(
    folder: Path,
    *,
    setup_ws_s: float = 2e-9,
    setup_vio: int = 0,
    hold_ws_s: float = 1e-10,
    hold_vio: int = 0,
    endpoints: int = 2,
    timed_cells: int = 2,
    check_setup: str = "",
    annotation: str = "Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n",
    ports: dict[str, str] | None = None,
    sdf_text: str | None = None,
    write_sdf: bool = True,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    port_map = ports or {"clk": "input", "a": "input", "y_b": "output"}
    (folder / "summary.txt").write_text(
        "\n".join([
            "clocks 1",
            "clock clk 100.000000",
            *(f"port {p} {d}" for p, d in port_map.items()),
            f"cells {max(3, timed_cells)}",
            f"timed_cells {timed_cells}",
            f"endpoints {endpoints}",
            f"setup_ws_s {setup_ws_s}",
            f"hold_ws_s {hold_ws_s}",
            f"setup_vio {setup_vio}",
            f"hold_vio {hold_vio}",
            "slew_vio 0",
            "cap_vio 0",
            "fanout_vio 0",
            "done 1",
        ]) + "\n",
        encoding="utf-8",
    )
    (folder / "check_setup.rpt").write_text(check_setup, encoding="utf-8")
    (folder / "annotation.rpt").write_text(annotation, encoding="utf-8")
    (folder / "limits.rpt").write_text("", encoding="utf-8")
    if write_sdf:
        default_sdf = (
            '(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns) (CELL (CELLTYPE "t") (INSTANCE))'
            '(CELL (CELLTYPE "INV") (INSTANCE u0) (DELAY (ABSOLUTE (IOPATH A Y (0.2::0.3) (0.2::0.3)))))'
            '(CELL (CELLTYPE "DFF") (INSTANCE u1) (DELAY (ABSOLUTE (IOPATH CK Q (0.4::0.5) (0.4::0.5))))))\n'
        )
        (folder / "chip.sdf").write_text(default_sdf if sdf_text is None else sdf_text, encoding="utf-8")


class ValidationAndConfigDefectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="chipauto defects ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "rtl.v").write_text("module defect_top; endmodule\n", encoding="utf-8")
        self.pads_file = self.root / "pads.toml"
        self.pads_file.write_text(PADS_TOML, encoding="utf-8")
        self.chip_file = self.root / "chip.toml"
        self.chip_file.write_text(PROJECT_TOML, encoding="utf-8")
        self.profile = load_profile()

    def _validate(self, *, run_name: str, design: Design | None = None,
                  pads_text: str | None = None, chip_text: str | None = None):
        if pads_text is not None:
            self.pads_file.write_text(pads_text, encoding="utf-8")
        if chip_text is not None:
            self.chip_file.write_text(chip_text, encoding="utf-8")
        cfg = load_project(self.chip_file)
        run_dir = self.root / run_name
        run_dir.mkdir()
        cli.snapshot_project(cfg, run_dir)
        result, rows = validate_project_configuration(cfg, run_dir, design or make_design(FULL_PORTS), self.profile)
        return result, {row.id: row for row in rows}

    def test_wrong_pad_direction_in_validation_fails_direction_check(self) -> None:
        bad = PADS_TOML.replace(
            '{ slot = 1, port = "q_out", pad_cell = "OPAD04", driver = "INVR04" }',
            '{ slot = 1, port = "q_out", pad_cell = "IPAD2D", driver = "none" }',
        )
        res, rows = self._validate(run_name="bad_dir", pads_text=bad)
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["pads.direction"].status, CheckStatus.FAIL)
        self.assertIn("q_out", rows["pads.direction"].message)
        self.assertEqual(rows["pads.port_coverage"].status, CheckStatus.PASS)

    def test_unknown_pad_cell_in_validation_fails_cell_check(self) -> None:
        bad = PADS_TOML.replace('pad_cell = "OPAD04"', 'pad_cell = "NO_SUCH_PAD"', 1)
        res, rows = self._validate(run_name="bad_cell", pads_text=bad)
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["pads.cell"].status, CheckStatus.FAIL)
        self.assertIn("NO_SUCH_PAD", rows["pads.cell"].message)

    def test_duplicate_pad_slot_and_port_in_validation_fail(self) -> None:
        dup_slot = PADS_TOML.replace(
            '{ slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
            '{ slot = 1, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
        )
        res, rows = self._validate(run_name="dup_slot", pads_text=dup_slot)
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["pads.slot_coverage"].status, CheckStatus.FAIL)
        self.assertIn("duplicate slots: [1]", rows["pads.slot_coverage"].message)

        dup_port = PADS_TOML.replace(
            '{ slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
            '{ slot = 12, port = "d_in", pad_cell = "IPAD2D", driver = "none" }',
        )
        res2, rows2 = self._validate(run_name="dup_port", pads_text=dup_port)
        self.assertEqual(res2.status, CheckStatus.FAIL)
        self.assertEqual(rows2["pads.port_coverage"].status, CheckStatus.FAIL)
        self.assertIn("mapped more than once: ['d_in']", rows2["pads.port_coverage"].message)
        self.assertIn("unmapped port bits: ['p12']", rows2["pads.port_coverage"].message)

    def test_omitted_pad_slot_and_empty_pad_map_fail(self) -> None:
        omitted = PADS_TOML.replace(
            '    { slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }\n',
            "",
        ).replace(",\n]", "\n]")
        res, rows = self._validate(run_name="omitted_slot", pads_text=omitted)
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["pads.slot_coverage"].status, CheckStatus.FAIL)
        self.assertIn("missing slots: [12]", rows["pads.slot_coverage"].message)
        self.assertEqual(rows["pads.port_coverage"].status, CheckStatus.FAIL)
        self.assertIn("p12", rows["pads.port_coverage"].message)

        empty = 'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\nslot = []\n'
        res2, rows2 = self._validate(run_name="empty_pads", pads_text=empty)
        self.assertEqual(res2.status, CheckStatus.FAIL)
        self.assertEqual(rows2["pads.slot_coverage"].status, CheckStatus.FAIL)
        self.assertEqual(rows2["pads.port_coverage"].status, CheckStatus.FAIL)

    def test_unspecified_unused_slot_is_rejected(self) -> None:
        missing_choice = PADS_TOML.replace(
            '{ slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
            '{ slot = 12 }',
        )
        p1 = self.root / "missing_choice.toml"
        p1.write_text(missing_choice, encoding="utf-8")
        with self.assertRaisesRegex(PadError, "slot\\[11\\]\\.port"):
            load_pad_map(p1)

        both_fields = PADS_TOML.replace(
            '{ slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
            '{ slot = 12, port = "p12", unused = "tie_low" }',
        )
        p2 = self.root / "both_fields.toml"
        p2.write_text(both_fields, encoding="utf-8")
        with self.assertRaisesRegex(PadError, "unknown keys in unused slot"):
            load_pad_map(p2)

        empty_policy = PADS_TOML.replace(
            '{ slot = 12, port = "p12", pad_cell = "IPAD2D", driver = "none" }',
            '{ slot = 12, unused = "" }',
        )
        p3 = self.root / "empty_policy.toml"
        p3.write_text(empty_policy, encoding="utf-8")
        with self.assertRaisesRegex(PadError, "slot\\[11\\]\\.unused"):
            load_pad_map(p3)

    def test_reset_missing_or_output_in_validation_fails_reset_check(self) -> None:
        no_rst = {k: v for k, v in FULL_PORTS.items() if k != "rst"}
        res, rows = self._validate(run_name="no_rst", design=make_design(no_rst))
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["config.reset"].status, CheckStatus.FAIL)
        self.assertIn("not found in design", rows["config.reset"].message)

        out_rst = {**FULL_PORTS, "rst": "output"}
        res2, rows2 = self._validate(run_name="out_rst", design=make_design(out_rst))
        self.assertEqual(res2.status, CheckStatus.FAIL)
        self.assertEqual(rows2["config.reset"].status, CheckStatus.FAIL)
        self.assertIn("not an input", rows2["config.reset"].message)

    def test_invalid_clock_and_reset_constraints_rejected_by_config(self) -> None:
        variants = (
            PROJECT_TOML.replace("period_ns = 100.0", "period_ns = -5.0"),
            PROJECT_TOML.replace("waveform_ns = [0.0, 50.0]", "waveform_ns = [0.0, 100.0]"),
            PROJECT_TOML.replace("transition_ns = 2.5", "transition_ns = 100.0"),
            PROJECT_TOML.replace("uncertainty_ns = 0.0", "uncertainty_ns = 100.0"),
            PROJECT_TOML.replace('kind = "synchronous"', 'kind = "asynchronous"'),
            PROJECT_TOML.replace('port = "rst"', 'port = "clk"', 1),
        )
        for index, text in enumerate(variants):
            with self.subTest(index=index):
                self.chip_file.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_project(self.chip_file)

    def test_missing_or_conflicting_io_constraints_rejected_by_config(self) -> None:
        variants = (
            PROJECT_TOML.replace('    { port = "rst", min_ns = 1.0, max_ns = 3.0 },\n', ""),
            PROJECT_TOML.replace(
                '    { port = "d_in", min_ns = 1.0, max_ns = 3.0 },',
                '    { port = "q_out", min_ns = 1.0, max_ns = 3.0 },',
            ),
            PROJECT_TOML.replace(
                '    { port = "p11", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }',
                '    { port = "q_out", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }',
            ),
            PROJECT_TOML.replace(
                '    { port = "d_in", min_ns = 1.0, max_ns = 3.0 },',
                '    { port = "clk", min_ns = 1.0, max_ns = 3.0 },',
            ),
            PROJECT_TOML.replace(
                '    { port = "p11", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }',
                '    { port = "rst", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }',
            ),
            PROJECT_TOML.replace(
                '{ port = "q_out", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }',
                '{ port = "q_out", min_ns = 1.0, max_ns = 5.0 }',
            ),
            PROJECT_TOML.replace("min_ns = 1.0, max_ns = 3.0", "min_ns = 4.0, max_ns = 3.0", 1),
        )
        for index, text in enumerate(variants):
            with self.subTest(index=index):
                self.chip_file.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_project(self.chip_file)

    def test_missing_output_constraint_in_validation_fails_io_coverage(self) -> None:
        extra_out = {**FULL_PORTS, "unconstrained_out": "output"}
        res, rows = self._validate(run_name="missing_out", design=make_design(extra_out))
        self.assertEqual(res.status, CheckStatus.FAIL)
        self.assertEqual(rows["config.io_coverage"].status, CheckStatus.FAIL)
        self.assertIn("unconstrained_out", rows["config.io_coverage"].message)


class ElaborationDefectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="chipauto elabdef ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "rtl.v").write_text("module defect_top; endmodule\n", encoding="utf-8")
        (self.root / "pads.toml").write_text(PADS_TOML, encoding="utf-8")
        (self.root / "chip.toml").write_text(PROJECT_TOML, encoding="utf-8")
        self.project = load_project(self.root / "chip.toml")
        self.yosys = write_fake_tool(self.root, "yosys")
        self.toolchain = Toolchain(self.root / "toolchain.toml", (self.yosys,), self.root, (), {}, {})

    def _run_stub_elab(self, run_name: str, cells: dict[str, dict]):
        run_dir = self.root / run_name
        (run_dir / "doctor").mkdir(parents=True)
        (run_dir / "doctor/doctor.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
        cli.snapshot_project(self.project, run_dir)
        elab_json = {
            "modules": {
                "defect_top": {
                    "ports": {
                        "clk": {"direction": "input", "bits": [1]},
                        "rst": {"direction": "input", "bits": [2]},
                        "d_in": {"direction": "input", "bits": [3]},
                        "q_out": {"direction": "output", "bits": [4]},
                    },
                    "cells": cells,
                    "netnames": {},
                }
            }
        }
        plan = self.root / f"{run_name}-plan.json"
        plan.write_text(json.dumps({
            "files": {
                "elab.json": json.dumps(elab_json),
                "deps.txt": "elab.json: 0000_rtl.v\n",
                "elab.log": "synthetic yosys ok\n",
            },
            "exit": 0,
        }), encoding="utf-8")
        spec = elaboration_stage(self.project, self.toolchain, run_dir)
        spec = dataclasses.replace(spec, command=(sys.executable, str(self.yosys.executable)))
        with mock.patch.dict(os.environ, {"CHIPAUTO_FAKE_TOOL_PLAN": str(plan)}):
            stage = execute_stages(run_dir, [spec]).stages[0]
        design = json.loads((run_dir / "stages/elaboration/design.json").read_text(encoding="utf-8"))
        return stage, {row["id"]: row for row in design["rows"]}

    def test_elaborated_async_reset_flop_fails_elaboration_stage(self) -> None:
        stage, rows = self._run_stub_elab("run_async", {
            "u_adff": {
                "type": "$adff",
                "parameters": {"CLK_POLARITY": "1", "ARST_POLARITY": "1", "WIDTH": "1"},
                "port_directions": {"CLK": "input", "ARST": "input", "D": "input", "Q": "output"},
                "connections": {"CLK": [1], "ARST": [2], "D": [3], "Q": [4]},
                "attributes": {"src": "0000_rtl.v:4.1"},
            }
        })
        self.assertEqual((stage.status, stage.failure_kind), (StageStatus.FAILED, "configuration"))
        self.assertEqual(rows["elab.async_or_latch"]["status"], "FAIL")
        self.assertIn("$adff", rows["elab.async_or_latch"]["message"])

    def test_elaborated_gated_clock_fails_elaboration_stage(self) -> None:
        stage, rows = self._run_stub_elab("run_gated", {
            "u_gate": {
                "type": "$and",
                "parameters": {},
                "port_directions": {"A": "input", "B": "input", "Y": "output"},
                "connections": {"A": [1], "B": [3], "Y": [5]},
                "attributes": {"src": "0000_rtl.v:5.1"},
            },
            "u_dff": {
                "type": "$dff",
                "parameters": {"CLK_POLARITY": "1", "WIDTH": "1"},
                "port_directions": {"CLK": "input", "D": "input", "Q": "output"},
                "connections": {"CLK": [5], "D": [3], "Q": [4]},
                "attributes": {"src": "0000_rtl.v:6.1"},
            },
        })
        self.assertEqual((stage.status, stage.failure_kind), (StageStatus.FAILED, "configuration"))
        self.assertEqual(rows["elab.single_clock"]["status"], "FAIL")
        self.assertIn("not on primary clock", rows["elab.single_clock"]["message"])


class MissingToolStageDefectTests(unittest.TestCase):
    def test_missing_tool_in_drc_stage_gives_not_run_and_blocks_presubmit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="chipauto missing tool ") as tmp:
            root = Path(tmp)
            run = root / "run"
            (run / "stages/assembly").mkdir(parents=True)
            (run / "resolved-project.json").write_text("{}", encoding="utf-8")
            gds = run / "stages/assembly/DEV_TOP.gds"
            gds.write_bytes(b"synthetic gds")
            done = [StageResult("assembly", StageStatus.SUCCEEDED,
                                artifacts=(Artifact("stages/assembly/DEV_TOP.gds", sha256_file(gds)),))]
            (run / "execution.json").write_text(json.dumps({
                "stages": [{"id": "assembly", "status": "succeeded",
                            "artifacts": [{"path": "stages/assembly/DEV_TOP.gds", "sha256": sha256_file(gds)}]}]
            }), encoding="utf-8")

            deck = root / "rules.drc"
            deck.write_text('m1.output("M1.1", "width")\n', encoding="utf-8")
            missing_klayout = root / "does-not-exist-klayout"
            toolchain = Toolchain(
                root / "toolchain.toml",
                (Tool("klayout", missing_klayout, ("-v",), "KLayout", "0" * 64),),
                root,
                (PdkFile("drc_deck", deck, sha256_file(deck)),),
                {}, {},
            )
            project = SimpleNamespace(
                name="defect_chip",
                top_cell="DEV_TOP",
                resources=SimpleNamespace(seed=1, threads=1, timeout_seconds=60),
            )
            profile = load_profile()
            specs = [drc_stage(project, profile, toolchain, run),
                     presubmit_stage(project, profile, toolchain, run)]
            summary = execute_stages(run, specs, existing_stages=done)
            stages = {s.id: s for s in summary.stages}

            self.assertEqual((stages["drc"].status, stages["drc"].failure_kind), (StageStatus.FAILED, "infrastructure"))
            self.assertEqual(stages["presubmit"].status, StageStatus.BLOCKED)
            self.assertEqual(stages["presubmit"].failed_ancestors, ("drc",))


class SignoffDefectTests(unittest.TestCase):
    def _assess(self, root: Path, **corner_kwargs):
        runs = []
        for kind in ("min", "typ", "max"):
            folder = root / kind
            write_sta_corner(folder, **(corner_kwargs if kind == "max" else {}))
            corner = sta.StaCorner(kind, kind, (root / f"{kind}.lib",), root / "a.spef")
            result = CommandResult(("sta",), str(folder), 0, False, False, None, "", "", "", 0.0)
            runs.append((corner, result, folder))
        checks = sta.assess_sta(
            Evidence(root, {"x": "0" * 64}),
            runs,
            "clk",
            100.0,
            {"a"},
            {"y_b"},
            "estimated",
        )
        return {c.id: c for c in checks}

    def test_impossible_setup_constraint_fails_timing_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found = self._assess(Path(tmp), setup_ws_s=-42.5e-9, setup_vio=1)
        self.assertEqual(found["timing_coverage"].status, CheckStatus.PASS)
        self.assertEqual(found["timing_setup"].status, CheckStatus.FAIL)
        self.assertIn("-42.500 ns", found["timing_setup"].message)
        self.assertEqual(found["timing_hold"].status, CheckStatus.PASS)
        self.assertEqual(found["timing_limits"].status, CheckStatus.PASS)

    def test_unclocked_register_and_zero_endpoints_fail_timing_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found = self._assess(
                Path(tmp) / "unclocked",
                check_setup="Warning: There is 1 register clock pin with no clock.\n",
            )
            self.assertEqual(found["timing_coverage"].status, CheckStatus.FAIL)
            self.assertIn("no clock", found["timing_coverage"].message)

            found_empty = self._assess(Path(tmp) / "zero_ep", endpoints=0)
            self.assertEqual(found_empty["timing_coverage"].status, CheckStatus.FAIL)
            self.assertIn("no timing endpoints", found_empty["timing_coverage"].message)

    def test_unconstrained_io_port_fails_timing_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found_in = self._assess(
                Path(tmp) / "extra_in",
                ports={"clk": "input", "a": "input", "extra_in": "input", "y_b": "output"},
            )
            self.assertEqual(found_in["timing_coverage"].status, CheckStatus.FAIL)
            self.assertIn("extra_in", found_in["timing_coverage"].message)

            found_out = self._assess(
                Path(tmp) / "extra_out",
                ports={"clk": "input", "a": "input", "y_b": "output", "extra_out": "output"},
            )
            self.assertEqual(found_out["timing_coverage"].status, CheckStatus.FAIL)
            self.assertIn("extra_out", found_out["timing_coverage"].message)

    def test_incomplete_annotation_report_gives_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found = self._assess(Path(tmp), annotation="truncated\n")
        for check_id in sta.TIMING_IDS:
            self.assertEqual(found[check_id].status, CheckStatus.NOT_RUN)

    def test_missing_empty_and_zero_delay_sdf_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = self._assess(root / "missing", write_sdf=False)
            self.assertEqual(missing["sdf_max"].status, CheckStatus.NOT_RUN)

            empty = self._assess(root / "empty", sdf_text="")
            self.assertEqual(empty["sdf_max"].status, CheckStatus.NOT_RUN)

            unbalanced = self._assess(root / "unbalanced", sdf_text='(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns)')
            self.assertEqual(unbalanced["sdf_max"].status, CheckStatus.NOT_RUN)

            no_delays = self._assess(
                root / "no_delays",
                sdf_text=(
                    '(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns) '
                    '(CELL (CELLTYPE "INV") (INSTANCE u0)) '
                    '(CELL (CELLTYPE "DFF") (INSTANCE u1)))'
                ),
            )
            self.assertEqual(no_delays["sdf_max"].status, CheckStatus.FAIL)
            self.assertIn("no nonzero IOPATH delay", no_delays["sdf_max"].message)

            few_instances = self._assess(
                root / "few_instances",
                timed_cells=4,
                sdf_text=(
                    '(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns) '
                    '(CELL (CELLTYPE "INV") (INSTANCE u0) (DELAY (ABSOLUTE (IOPATH A Y (0.2::0.3))))))'
                ),
            )
            self.assertEqual(few_instances["sdf_max"].status, CheckStatus.FAIL)
            self.assertIn("1 SDF instances for 4 timed cells", few_instances["sdf_max"].message)

    def test_failing_testbench_and_probe_defects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "sim.log"
            log.write_text("PASS: ok\nFAIL: bad\n", encoding="utf-8")
            ev = Evidence(root, {"x": "0" * 64})

            failing = sim.assess_tests(ev, "rtl_tests", [{"label": "rtl", "log": log, "passes": 1, "fails": 1}], 2)
            self.assertEqual(failing.status, CheckStatus.FAIL)

            wrong_count = sim.assess_tests(ev, "rtl_tests", [{"label": "rtl", "log": log, "passes": 1, "fails": 0}], 2)
            self.assertEqual(wrong_count.status, CheckStatus.FAIL)

            empty = sim.assess_tests(ev, "rtl_tests", [{"label": "rtl", "log": log, "error": "printed no PASS/FAIL lines"}], 2)
            self.assertEqual(empty.status, CheckStatus.NOT_RUN)

            plain = {"label": "plain", "log": log, "probe": (4, 0)}
            sdf_err = {"label": "max", "log": log, "probe": (4, 100), "sdf_errors": ["SDF ERROR: scope missing"], "sdf_unmatched": []}
            self.assertEqual(sim.assess_probe(ev, plain, [sdf_err]).status, CheckStatus.FAIL)

            sdf_zero = {"label": "max", "log": log, "probe": (4, 0), "sdf_errors": [], "sdf_unmatched": []}
            self.assertEqual(sim.assess_probe(ev, plain, [sdf_zero]).status, CheckStatus.FAIL)

            missing_probe = {"label": "max", "log": log, "probe": None}
            self.assertEqual(sim.assess_probe(ev, plain, [missing_probe]).status, CheckStatus.NOT_RUN)


if __name__ == "__main__":
    unittest.main()
