import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from chipauto.config import load_project
from chipauto.config.pads import build_pad_plan, load_pad_map
from chipauto.runner.execution import sha256_file
from chipauto.targets.scl_c1d.stages.constraints import build_constraints
from chipauto.targets.scl_c1d.stages.pnr import pnr_stage
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.toolchain import Tool, Toolchain

from test_fanout_repair import buffer_library
from test_physical_flow import DUMMY_LEF


class PnrConstraintsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sdc-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        repo = Path(__file__).resolve().parents[3]
        # The S8 RTL is private and not in the repository; these tests only need the project settings.
        project = self.root / "s8"
        shutil.copytree(repo / "projects/s8", project, ignore=shutil.ignore_patterns("builds", "rtl"))
        (project / "rtl").mkdir()
        (project / "rtl/s8.v").write_text("// stand-in\n", encoding="utf-8")
        self.project = load_project(project / "chip.toml")
        self.profile = load_profile()
        self.plan = build_pad_plan(load_pad_map(self.project.pads), self.profile)
        tool = self.root / "openroad"
        tool.write_text("synthetic executable identity", encoding="utf-8")
        self.toolchain = Toolchain(self.root / "toolchain.toml",
            (Tool("openroad", tool, ("-version",), "OpenROAD", sha256_file(tool)),),
            self.root, (), {}, {})
        self.ports = {}
        for pad in self.plan["pads"]:
            if pad["kind"] != "signal":
                continue
            base = pad["port"].split("[")[0]
            self.ports.setdefault(base, {"direction": pad["direction"], "canonical_bits": []})
            self.ports[base]["canonical_bits"].append(pad["port"])
        for port in self.ports.values():
            port["canonical_bits"].sort()
            port["width"] = len(port["canonical_bits"])

    def prepare(self, name, project, corrupt=None):
        run = self.root / name
        run.mkdir()
        (run / "resolved-project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")
        (run / "pad-plan.json").write_text(json.dumps(self.plan), encoding="utf-8")
        stages = []
        for stage, files in {
            "technology": {"tech.lef": "tech", "cells.lef": DUMMY_LEF, **{
                    f"{kind}_{corner}.lib": buffer_library(self.profile.synthesis.buffer_cell)
                    for kind in ("core", "pads") for corner in ("min", "typ", "max")},
                "work/core.gds": "gds",
                "technology.json": json.dumps({"pad_terminals_um": {
                    "OPAD04": [180.0, 184.0], "IPAD2D": [200.0, 203.0],
                    "IPAD3D": [210.0, 213.0], "IPAD30": [200.0, 203.0]}})},
            "synthesis": {"mapped.v": "mapped",
                          "impl.sdc": build_constraints(project, self.profile, self.plan, self.ports).text}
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
        if corrupt:
            (run / corrupt).write_text("unrecorded change", encoding="utf-8")
        output = run / "prepared"
        output.mkdir()
        envelope = pnr_stage(project, self.profile, self.toolchain, run).prepare(output)
        return output, envelope

    def test_duplicate_scalar_alias(self):
        from types import SimpleNamespace as NS
        project = NS(clock=self.project.clock, io=NS(inputs=[], outputs=[]))
        ports = {project.clock.port: {"width": 1, "direction": "input", "canonical_bits": [project.clock.port]}}
        plan = {"pads": [{"kind": "signal", "port": project.clock.port, "cell": "input"}]}
        for name, direction in (("d", "input"), ("q", "output")):
            ports[name] = {"width": 1, "direction": direction, "canonical_bits": [name]}
            plan["pads"].append({"kind": "signal", "port": name, "cell": direction})
            getattr(project.io, direction + "s").append(NS(port=name, min_ns=1, max_ns=2, load_pf=1))
        profile = NS(pad_cells={"input": NS(direction="input", core_pin="Y", max_core_load_pf=2),
                                "output": NS(direction="output", core_pin="A", max_pad_load_pf=2, core_pin_capacitance_pf=1)})
        self.assertFalse(build_constraints(project, profile, plan, ports).failed)
        for delays in (project.io.inputs, project.io.outputs):
            delays.append(NS(port=delays[0].port + "[0]", min_ns=4, max_ns=5, load_pf=1))
            with self.subTest(port=delays[0].port):
                self.assertTrue(build_constraints(project, profile, plan, ports).failed)
            delays.pop()

    def test_repair_inputs_and_restored_delays(self):
        project = replace(self.project, physical=replace(self.project.physical, hold_margin_ns=0.75,
                                                         input_hold_margin_ns=4.25))
        output, envelope = self.prepare("repair", project)
        config = json.loads((output / "pnr_config.json").read_text())
        self.assertEqual((config["hold_margin_ns"], config["input_hold_margin_ns"]), (0.75, 4.25))
        row, = [r for r in envelope.inputs if r["path"] == "fanout.tcl"]
        self.assertEqual(row["sha256"], sha256_file(output / "fanout.tcl"))
        fanout = (output / "fanout.tcl").read_text()
        self.assertIn("set FO_BUF_IN DATA", fanout)
        self.assertIn("set FO_BUF_OUT RESULT", fanout)
        self.assertIn("proc repair_fanout_load ", fanout)
        tcl = (output / "pnr.tcl").read_text()
        before, after = tcl.split("repair_timing -hold -hold_margin 0.75\n")
        original = [line for line in (output / "impl.sdc").read_text().splitlines()
                    if line.startswith("set_input_delay ") and " -min " in line]
        self.assertEqual(len(original), len(project.io.inputs))
        self.assertEqual(after.split("report_worst_slack")[0].splitlines(), original)
        for line in original:
            value = line.split(" -min ")[1].split()[0]
            self.assertIn(line.replace(value, f"[expr {{{value} - 4.25 + 0.75}}]"), before)
        self.assertNotIn("[expr", (output / "impl.sdc").read_text())
        self.assertNotIn("set_input_delay", (output / "route.tcl").read_text())

    def test_resolved_sdc_is_consumed_by_placement_and_routing(self):
        output, envelope = self.prepare("base", self.project)
        self.assertIn("read_sdc $::env(SDC)", (output / "pnr.tcl").read_text())
        self.assertIn("read_sdc impl.sdc", (output / "route.tcl").read_text())
        self.assertNotIn("set_load 1.0", (output / "pnr.tcl").read_text())
        row, = [r for r in envelope.inputs if r["path"] == "impl.sdc"]
        self.assertEqual(row["sha256"], sha256_file(output / "impl.sdc"))
        self.assertIn("set_load 1.100000", (output / "impl.sdc").read_text())

    def test_changed_waveform_uncertainty_and_io_delays_change_consumed_sdc(self):
        project = replace(self.project, clock=replace(self.project.clock, waveform_ns=(0.0, 35.0), uncertainty_ns=5.0),
            io=replace(self.project.io, inputs=tuple(replace(p, min_ns=2.0, max_ns=12.0) for p in self.project.io.inputs)))
        original, _ = self.prepare("original", self.project)
        variant, _ = self.prepare("variant", project)
        self.assertNotEqual((original / "impl.sdc").read_bytes(), (variant / "impl.sdc").read_bytes())
        text = (variant / "impl.sdc").read_text()
        self.assertIn("-waveform {0.000000 35.000000}", text)
        self.assertIn("set_clock_uncertainty 5.000000", text)
        self.assertIn("-max 12.000000", text)

    def test_unrecorded_netlist_or_pad_plan_change_is_rejected(self):
        for index, path in enumerate(("stages/synthesis/mapped.v", "pad-plan.json")):
            with self.subTest(path=path), self.assertRaisesRegex((RuntimeError, ValueError), "hash mismatch"):
                self.prepare(f"corrupt{index}", self.project, corrupt=path)

    def test_clock_and_data_inputs_use_driving_cell_with_transitions(self):
        result = build_constraints(self.project, self.profile, self.plan, self.ports)
        self.assertFalse(result.failed, [r.message for r in result.rows if r.status == "FAIL"])
        lines = result.text.splitlines()
        self.assertNotIn("set_input_transition", result.text)
        clk = self.project.clock
        clk_pad = next(p for p in self.plan["pads"] if p.get("kind") == "signal" and p.get("port") == clk.port)
        clk_cell = self.profile.pad_cells[clk_pad["cell"]]
        self.assertIn(
            f"set_driving_cell -lib_cell {clk_pad['cell']} -pin {clk_cell.core_pin} "
            f"-input_transition_rise {clk.transition_ns:.6f} -input_transition_fall {clk.transition_ns:.6f} "
            f"[get_ports {{{clk.port}}}]",
            lines,
        )
        self.assertEqual(result.translation["clock"]["pad_cell"], clk_pad["cell"])
        self.assertEqual(result.translation["clock"]["pad_core_pin"], clk_cell.core_pin)
        self.assertEqual(result.translation["clock"]["max_core_load_pf"], clk_cell.max_core_load_pf)
        for item in result.translation["inputs"]:
            self.assertIn(
                f"set_driving_cell -lib_cell {item['pad_cell']} -pin {item['pad_core_pin']} "
                f"-input_transition_rise {clk.transition_ns:.6f} -input_transition_fall {clk.transition_ns:.6f} "
                f"[get_ports {{{item['wrapper_port']}}}]",
                lines,
            )

    def test_clock_without_pad_or_with_output_pad_fails(self):
        no_clk_plan = {"pads": [p for p in self.plan["pads"] if p.get("port") != self.project.clock.port]}
        res = build_constraints(self.project, self.profile, no_clk_plan, self.ports)
        self.assertTrue(res.failed)
        self.assertIn(f"clock port {self.project.clock.port!r} has no active pad slot", res.rows[0].message)
        self.assertNotIn("set_driving_cell", "\n".join(l for l in res.text.splitlines() if f"[get_ports {{{self.project.clock.port}}}]" in l))
        self.assertIsNone(res.translation["clock"]["pad_cell"])
        self.assertIsNone(res.translation["clock"]["pad_core_pin"])
        self.assertIsNone(res.translation["clock"]["max_core_load_pf"])

        out_cell = next(name for name, cell in self.profile.pad_cells.items() if cell.direction == "output")
        bad_clk_plan = {"pads": [
            ({**p, "cell": out_cell} if p.get("port") == self.project.clock.port else p)
            for p in self.plan["pads"]
        ]}
        res2 = build_constraints(self.project, self.profile, bad_clk_plan, self.ports)
        self.assertTrue(res2.failed)
        self.assertIn(f"clock pad for {self.project.clock.port!r} has no qualified input cell", res2.rows[0].message)
        self.assertIsNone(res2.translation["clock"]["pad_cell"])

    def test_clock_name_needing_brace_quoting(self):
        from types import SimpleNamespace as NS
        clk_name = "clk[0]"
        clk = NS(port=clk_name, period_ns=20.0, waveform_ns=(0.0, 10.0), transition_ns=1.25, uncertainty_ns=0.5)
        project = NS(clock=clk, io=NS(inputs=[], outputs=[]))
        ports = {clk_name: {"width": 1, "direction": "input", "canonical_bits": [clk_name]}}
        plan = {"pads": [{"kind": "signal", "port": clk_name, "cell": "IPAD_CLK"}]}
        profile = NS(pad_cells={"IPAD_CLK": NS(direction="input", core_pin="Y", max_core_load_pf=1.5)})
        res = build_constraints(project, profile, plan, ports)
        self.assertFalse(res.failed, [r.message for r in res.rows if r.status == "FAIL"])
        self.assertIn(
            "set_driving_cell -lib_cell IPAD_CLK -pin Y "
            "-input_transition_rise 1.250000 -input_transition_fall 1.250000 "
            "[get_ports {clk[0]}]",
            res.text.splitlines(),
        )
        self.assertEqual(res.translation["clock"]["pad_cell"], "IPAD_CLK")
        self.assertEqual(res.translation["clock"]["pad_core_pin"], "Y")
        self.assertEqual(res.translation["clock"]["max_core_load_pf"], 1.5)
