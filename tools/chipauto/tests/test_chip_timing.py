"""Whole-chip timing with synthetic pad libraries and recorded tool reports."""
from contextlib import chdir
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from chipauto.signoff import runner, wire_bounds
from chipauto.targets.scl_c1d.stages.def_model import Component, Net, RoutedDef, Wire

from chipauto.runner.execution import Assessment, CommandResult, StageSpec, sha256_file
from chipauto.runner.results import CheckStatus
from chipauto.signoff.evidence import Evidence
from chipauto.signoff.sta import StaCorner
from chipauto.stages.library_model import parse_liberty
from chipauto.targets.scl_c1d.stages import chip_timing as chip

LIB = """library(toy) {
 cell(Receive) { pin(EXT) { direction : input; } pin(INNER) { direction : output; } }
 cell(Send) { pin(D) { direction : input; } pin(Z) { direction : output; } }
}"""
FP = {"pads": [
    dict(pad=1, port="tick", dir="in", core_port="tick", cell="Receive"),
    dict(pad=2, port="d", dir="in", core_port="d", cell="Receive"),
    dict(pad=3, port="q", dir="out", core_port="q_b", cell="Send"),
]}
KINDS = ("min", "typ", "max")
SUMMARY = """clocks 1
clock tick 17
port PAD1 input
port PAD2 input
port PAD3 output
cells 9
timed_cells 7
endpoints 3
setup_ws_s 2e-9
hold_ws_s 1e-9
setup_vio 0
hold_vio 0
slew_vio 0
cap_vio 0
fanout_vio 0
report_files 5
done 1
"""


CORE = """library(toy) {
 cell(Gate) { pin(A) { direction : input; } pin(B) { direction : input; } pin(Y) { direction : output; } }
 cell(Store) { ff(Q,N) { clocked_on : K; } pin(K) { direction : input; clock : true; }
               pin(D) { direction : input; } pin(Q) { direction : output; } }
}"""
ROUTE = RoutedDef("toy_core", (Component("g", "Gate", 0, 0), Component("h", "Gate", 0, 0),
                               Component("s", "Store", 0, 0)), (), (
    Net("tick", (("PIN", "tick"), ("g", "A"))), Net("branch", (("g", "Y"), ("h", "A"))),
    Net("d", (("PIN", "d"), ("g", "B"), ("s", "D"))),
    Net("leaf", (("h", "Y"), ("s", "K"))), Net("q_b", (("s", "Q"), ("PIN", "q_b")))),
    tuple(Wire(n, "ToyLayer", (0, 0, 1010, 10)) for n in ("tick", "branch", "leaf", "q_b", "d")), ())
SPEF = """*SPEF "ieee 1481-1999"
*DESIGN "toy_core"
*DIVIDER /
*DELIMITER :
*C_UNIT 1 PF
*NAME_MAP
*1 tick
*2 g
*PORTS
tick I
d I
q_b O
*D_NET *1 1.00
*CONN
*P tick I
*I *2:A I
*CAP
1 tick 0.25
2 *1:77 7.50e-1
*RES
1 tick *1:77 10.000
2 *1:77 *2:A 9
*END
*D_NET d 1
*CONN
*P d I
*CAP
1 d 1
*END
*D_NET q_b 1
*CONN
*P q_b O
*CAP
1 q_b 1
*END
*D_NET branch 1
*CONN
*I *2:Y O
*CAP
1 *2:Y 1
*END
*D_NET leaf 1
*CONN
*I h:Y O
*CAP
1 h:Y 1
*END
"""


class ChipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = root = Path(temp.name).resolve()
        self.stage = root / "stages/chip_sta"
        self.stage.mkdir(parents=True)
        self.project = NS(top="toy", resources=NS(seed=2, threads=2, timeout_seconds=12),
                          clock=NS(port="tick", period_ns=17, waveform_ns=(1, 8), uncertainty_ns=.15, transition_ns=.7),
                          io=NS(inputs=[NS(port="d", min_ns=-.4, max_ns=2)],
                                outputs=[NS(port="q", min_ns=.3, max_ns=4, load_pf=7, receiver_max_transition_ns=None)]))
        profile = NS(signal_slots=[NS(slot=i) for i in range(1, 5)], parasitics=NS(validated=False))
        tool = NS(name="openroad", executable=Path(sys.executable), sha256=sha256_file(Path(sys.executable)))
        self.spec = chip.chip_sta_stage(self.project, profile, NS(tool=lambda _: tool), root)
        (root / "resolved-project.json").write_text("{}")
        route = patch.object(chip, "read_def", return_value=ROUTE)
        route.start()
        self.addCleanup(route.stop)
        tech = {"tech.lef": "LAYER ToyLayer\n TYPE ROUTING ; CAPACITANCE CPERSQDIST 2 ; EDGECAPACITANCE 0.49 ;\nEND ToyLayer\n",
                "cells.lef": "cells"}
        for kind in KINDS:
            tech[f"core_{kind}.lib"] = CORE
            tech[f"pads_{kind}.lib"] = LIB
        stages = []
        for name, files in (("technology", tech), ("pnr", {"floorplan.json": json.dumps(FP), "routed.v": "toy", "routed.def": "route"}),
                            ("sta", {"parasitics.json": json.dumps(dict(plausible=False, spef="core-estimated.spef")),
                                     "core-estimated.spef": SPEF, "core.spef": SPEF})):
            folder = root / "stages" / name
            folder.mkdir()
            for file, body in files.items():
                (folder / file).write_text(body)
            artifacts = [vars(Evidence(root, {}).art(folder / file)) for file in files]
            row = dict(id=name, status="succeeded", artifacts=artifacts)
            if name == "sta":
                row.update(status="failed", failure_kind="design")
            stages.append(row)
        (root / "execution.json").write_text(json.dumps(dict(stages=stages)))
        self.cells = parse_liberty(root / "stages/technology/pads_min.lib").cells

    def test_chip_spef_boundary_and_internal_nodes(self):
        plain = SPEF.replace("*NAME_MAP\n*1 tick\n*2 g\n", "").replace("*1", "tick").replace("*2", "g")
        for body in (SPEF, plain):
            output = chip.chip_spef(body, FP, self.cells, "toy_core")
            for part in ('*DESIGN "chip"', "core_tick", "*I xpad1:INNER O", "*I xpad3:D I",
                         "1 xpad1:INNER 0.25", "7.50e-1", "10.000", "u_core/g", "u_core/branch"):
                self.assertIn(part, output)
            self.assertNotIn("*PORTS", output)
            altered = chip.chip_spef(body.replace("0.25", "13.25").replace("1.00", "14.00"), FP, self.cells, "toy_core")
            self.assertIn("1 xpad1:INNER 13.25", altered)
            self.assertEqual(output.count("*D_NET"), body.count("*D_NET"))
        with self.assertRaises(ValueError):
            chip.chip_spef(SPEF.replace("*END", "", 1), FP, self.cells, "toy_core")

    def test_runner_uses_all_fifteen_scripts_in_order(self):
        self.spec.prepare(self.stage)
        plan = json.loads((self.stage / "plan.json").read_text())
        self.assertEqual(self.spec.timeout_s, 15 * plan["timeout_s"] + 60)

        def tool(argv, folder, *args, **kwargs):
            (folder / "summary.txt").write_text(SUMMARY)
            return CommandResult(tuple(argv), str(folder), 0, False, False, None, "", "", "", 0)

        with chdir(self.stage), patch("chipauto.signoff.sta.run_command", side_effect=tool):
            self.assertEqual(runner.main(["plan.json"]), 0)
        rows = json.loads((self.stage / "sta-runs.json").read_text())
        expected = list(KINDS) + [f"{case}/{k}" for case in wire_bounds.CASES for k in KINDS]
        self.assertEqual([row["corner"] for row in rows], expected)
        for key in expected:
            spef = key.split("/")[0] if "/" in key else "chip"
            script = (self.stage / key / "sta.tcl").read_text()
            self.assertIn("read_spef {" + (self.stage / (spef + ".spef")).as_posix() + "}", script)

    def test_report_hashes_detect_a_cleared_setup_warning(self):
        folder = self.reports()
        report = folder / "check_setup.rpt"
        report.write_text("unconstrained endpoint\n")
        self.assess("chip_timing_coverage")
        report.write_text("")
        self.assess(incomplete=True, seal=False)

    def test_invalid_capacitor_inventory(self):
        source = self.run_dir / "empty.spef"
        source.write_text(SPEF.replace("1 h:Y 1", "1 h:Y 0"))
        with self.assertRaisesRegex(ValueError, "leaf"):
            wire_bounds.write_case(source, self.run_dir / "light.spef", {"leaf": .001})

    def test_same_board_pin_slew_and_cap(self):
        folder = self.reports()
        (folder / "limits.rpt").write_text("max slew\nxpad3/Z 2 4 (VIOLATED)\n"
                                           "max capacitance\nxpad3/Z 3 7 -4 (VIOLATED)\n")
        (folder / "summary.txt").write_text(SUMMARY.replace("slew_vio 0", "slew_vio 1").replace("cap_vio 0", "cap_vio 1"))
        checks = self.assess("chip_pad_slew", "chip_timing_limits")
        self.assertIn("capacitance", checks["chip_timing_limits"].message)
        self.assertIn("slew", checks["chip_pad_slew"].message)

    def test_zero_raw_is_not_run_for_bounds(self):
        raw = self.run_dir / "stages/sta/core.spef"
        raw.write_text(SPEF.replace("*D_NET leaf 1", "*D_NET leaf 0"))
        path = self.run_dir / "execution.json"
        data = json.loads(path.read_text())
        for row in data["stages"][-1]["artifacts"]:
            row["sha256"] = sha256_file(self.run_dir / row["path"])
        path.write_text(json.dumps(data))
        self.reports()
        path = self.stage / "sta-runs.json"
        path.write_text(json.dumps(json.loads(path.read_text())[:3]))
        checks = self.assess(incomplete=True)
        self.assertEqual(checks["chip_timing_setup"].status, CheckStatus.PASS)
        self.assertEqual(checks["chip_timing_wire_bounds"].status, CheckStatus.NOT_RUN)
        self.assertIn("leaf", checks["chip_timing_wire_bounds"].message)

    def test_plausible_reference_uses_larger_value(self):
        source = self.run_dir / "stages/sta/core.spef"
        estimates = {"tick": .7, "q_b": 2}
        self.assertEqual(wire_bounds.reference_nets(source, estimates, True), {"tick": 1, "q_b": 2})
        self.assertEqual(wire_bounds.reference_nets(source, estimates, False), estimates)

    def test_gated_clock_and_storage(self):
        lib = self.run_dir / "clock.lib"
        lib.write_text(CORE.replace("cell(Gate) {", "cell(Gate) { clock_gating_integrated_cell : latch_posedge;"
                                   " latch(X,Y) { enable : A; }"))
        self.assertEqual(wire_bounds.clock_nets(ROUTE, lib, "tick"), {"tick", "branch", "leaf"})

    def test_reject_incomplete_limits_without_violations(self):
        folder = self.reports()
        (folder / "limits.rpt").write_text("max slew\nPin Limit Slew Slack\n----\n")
        self.assess(incomplete=True)

    def test_wire_cases_and_clock_tree(self):
        lib = self.run_dir / "stages/technology/core_min.lib"
        self.assertEqual(wire_bounds.clock_nets(ROUTE, lib, "tick"), {"tick", "branch", "leaf"})
        cases = wire_bounds.bound_nets({"tick": 2, "d": 4}, {"tick"})
        self.assertEqual(cases["heavy"], {"tick": 3, "d": 6})
        self.assertLess(cases["light"]["tick"], 1e-4)
        self.assertEqual(cases["clock_heavy"]["tick"], 3)
        self.assertEqual(cases["clock_light"]["d"], 6)
        self.assertEqual(cases["clock_heavy"]["d"], cases["light"]["d"])
        self.assertEqual(cases["clock_light"]["tick"], cases["light"]["tick"])
        self.reports()
        self.assertIn("xpad1:INNER 0.375", (self.stage / "clock_heavy.spef").read_text())

    def test_bound_violations(self):
        self.reports()
        folder = self.stage / "clock_heavy/min"
        (folder / "summary.txt").write_text(SUMMARY.replace("hold_ws_s 1", "hold_ws_s -1").replace("hold_vio 0", "hold_vio 1"))
        path = folder / "min.rpt"
        path.write_text(path.read_text().replace("MET", "VIOLATED"))
        msg = self.assess("chip_timing_wire_bounds")["chip_timing_wire_bounds"].message
        self.assertIn("clock_heavy/min", msg)
        self.assertIn("y/D", msg)
        self.assertIn("hold", msg)
        path.write_text(path.read_text().replace("VIOLATED", "MET"))
        (folder / "summary.txt").write_text(SUMMARY)
        folder = self.stage / "heavy/max"
        (folder / "summary.txt").write_text(SUMMARY.replace("slew_vio 0", "slew_vio 1"))
        limits = folder / "limits.rpt"
        limits.write_text("max slew\nxpad3/Z 2 3 (VIOLATED)\n")
        self.assess()
        limits.write_text("max slew\nu_core/h/Y 2 3 (VIOLATED)\n")
        msg = self.assess("chip_timing_wire_bounds")["chip_timing_wire_bounds"].message
        self.assertIn("heavy/max", msg)
        self.assertIn("u_core/h/Y", msg)
        limits.unlink()
        self.assess(incomplete=True)

    def test_zero_capacitance_cannot_be_scaled(self):
        raw = self.run_dir / "zero.spef"
        raw.write_text(SPEF.replace("*D_NET leaf 1", "*D_NET leaf 0"))
        with self.assertRaisesRegex(ValueError, "leaf"):
            wire_bounds.write_case(raw, self.run_dir / "case.spef", {"leaf": 1})

    def test_wrapper(self):
        pads = FP["pads"][:1] + [dict(FP["pads"][1], port=f"d[{i}]", core_port=f"d[{i}]", pad=i+5)
                                for i in (1, 0)] + [FP["pads"][2], dict(kind="power"), dict(unused="frame")]
        text = chip.chip_netlist(dict(pads=pads), self.cells, "toy_core")
        for part in ("wire [1:0] core_d", ".d(core_d)", "Receive xpad6 (.EXT(PAD6), .INNER(core_d[1]))",
                     "Send xpad3 (.D(core_q_b), .Z(PAD3))", "toy_core u_core", ".q_b(core_q_b)"):
            self.assertIn(part, text)
        self.assertEqual(text.count(" xpad"), 4)
        self.assertIn("PIN INNER", chip.pad_outline_lef(self.cells))
        invalid = self.run_dir / "invalid.lib"
        invalid.write_text(LIB.replace("direction : output", "direction : input"))
        with self.assertRaises(ValueError):
            chip.chip_netlist(FP, parse_liberty(invalid).cells, "toy_core")

    def test_board_constraints_and_script(self):
        text = chip.chip_sdc(self.project, FP)
        for part in ("-period 17 -waveform {1 8} [get_ports {PAD1}]", "set_clock_uncertainty 0.15",
                     "set_propagated_clock [all_clocks]", "set_input_transition 0.7 [get_ports {PAD1}]",
                     "set_input_transition 0.7 [get_ports {PAD2}]", "-min -0.4 [get_ports {PAD2}]",
                     "-max 2 [get_ports {PAD2}]", "-min 0.3 [get_ports {PAD3}]", "-max 4 [get_ports {PAD3}]",
                     "set_load 7 [get_ports {PAD3}]"):
            self.assertIn(part, text)
        corner = StaCorner("min", "min", (Path("a.lib"), Path("b.lib")), Path("a.spef"))
        script = chip.chip_sta_script("chip", Path("chip.v"), Path("chip.sdc"), corner, (Path("pads.lef"),))
        order = ["read_lef", "read_liberty {b.lib}", "read_verilog {routed.v}", "read_verilog {chip.v}",
                 "link_design -hier chip", "read_sdc", "read_spef {a.spef}", "get_cells -hierarchical",
                 "get_pins -hierarchical", "report_check_types", "max_slew_violation_count", "done 1"]
        self.assertEqual(sorted(map(script.index, order)), list(map(script.index, order)))
        self.assertNotIn("-path u_core", script)
        self.assertNotIn("write_sdf", script)

    def reports(self):
        self.spec.prepare(self.stage)
        rows = [dict(corner=k, returncode=0, timed_out=False) for k in KINDS]
        rows.extend(dict(corner=f"{case}/{k}", returncode=0, timed_out=False)
                    for case in ("light", "heavy", "clock_heavy", "clock_light") for k in KINDS)
        (self.stage / "sta-runs.json").write_text(json.dumps(rows))
        for row in rows:
            folder = self.stage / row["corner"]
            folder.mkdir(parents=True)
            (folder / "sta.tcl").write_text("script")
            (folder / "summary.txt").write_text(SUMMARY)
            (folder / "pads.rpt").write_text("xpad1 Receive\nxpad2 Receive\nxpad3 Send\ndone\n")
            (folder / "annotation.rpt").write_text("Found 3 unannotated drivers.\n PAD1\n PAD2\n xpad3/Z\n"
                                                   "Found 0 partially unannotated drivers.\n")
            for name in ("check_setup.rpt", "limits.rpt", "sta.stdout.log", "sta.stderr.log"):
                (folder / name).touch()
            for delay in ("max", "min"):
                (folder / f"{delay}.rpt").write_text(f"Startpoint: x\nEndpoint: y\nPath Type: {delay}\n 0.1 ^ y/D (Store)\n data arrival time\nslack (MET)\n")
        return self.stage / "typ"

    def assess(self, *failed, incomplete=False, seal=True):
        if seal:
            path = self.stage / "sta-runs.json"
            rows = json.loads(path.read_text())
            for row in rows:
                row["reports"] = chip.report_hashes(self.stage / row["corner"])
            path.write_text(json.dumps(rows))
        result = CommandResult((), str(self.stage), 0, False, False, None, "", "", "", 0)
        assessment = self.spec.assess(self.stage, result, ())
        checks = {c.id: c for c in assessment.checks}
        self.assertEqual(len(checks), 6)
        if incomplete:
            self.assertEqual(assessment.failure_kind, "infrastructure")
            self.assertTrue(any(c.status == CheckStatus.NOT_RUN for c in checks.values()))
        else:
            for name, check in checks.items():
                self.assertEqual(check.status, CheckStatus.FAIL if name in failed else CheckStatus.PASS, check.message)
                self.assertIn("core-estimated.spef", check.message)
                self.assertTrue(check.evidence)
            self.assertEqual(assessment.failure_kind, "design" if failed else None)
        return checks

    def test_diagnostic_pass_and_changed_spef(self):
        self.reports()
        self.assertEqual(self.spec.diagnostic_inputs, ("sta",))
        self.assertIn("unused slots 4", self.assess()["chip_timing_coverage"].message)
        (self.stage / "core-estimated.spef").write_text("changed")
        self.assess(incomplete=True)

    def test_producer(self):
        source = self.run_dir / "stages/sta/core-estimated.spef"
        check = Evidence(self.run_dir, {"spef": sha256_file(source)}).result("parasitic_validation", False, "diagnostic", [source])
        producer = StageSpec("sta", ("dummy",), assess=lambda *_: Assessment((check,), "design"))
        self.assertEqual(chip.with_parasitic_artifacts(producer).assess(None, None, ()).extra_artifacts, check.evidence)
        source.write_text("changed")
        with self.assertRaises(RuntimeError):
            self.spec.prepare(self.stage)

    def test_coverage(self):
        folder = self.reports()
        for name, old, new in (("annotation.rpt", "PAD2", "u_core/g/Y"), ("annotation.rpt", "PAD2", "xpad2/INNER"),
                               ("summary.txt", "tick 17", "tick 18"), ("summary.txt", "done", "undriven u_core/g/D\ndone"),
                               ("pads.rpt", "xpad2", "xpad1"), ("check_setup.rpt", "", "unconstrained")):
            with self.subTest(new=new):
                path = folder / name
                body = path.read_text()
                path.write_text(body.replace(old, new))
                self.assess("chip_timing_coverage")
                path.write_text(body)

    def test_unloaded_core_outputs_need_no_wire(self):
        folder = self.reports()
        body = (folder / "annotation.rpt").read_text()
        for pin, allowed in (("u_core/ff/QB", True), ("xpad1/INNER", False)):
            with self.subTest(pin=pin):
                (folder / "summary.txt").write_text(SUMMARY.replace("cells 9", f"unloaded {pin}\ncells 9", 1))
                (folder / "annotation.rpt").write_text(body.replace("Found 3", "Found 4", 1).replace(" PAD1\n", f" PAD1\n {pin}\n", 1))
                checks = self.assess(*(() if allowed else ("chip_timing_coverage",)))
                self.assertEqual(pin in checks["chip_timing_coverage"].message, not allowed)

    def test_paths(self):
        folder = self.reports()
        for kind, delay in (("hold", "min"), ("setup", "max")):
            path = folder / f"{delay}.rpt"
            original = path.read_text()
            path.write_text(original.replace("MET", "VIOLATED"))
            (folder / "summary.txt").write_text(SUMMARY.replace(f"{kind}_vio 0", f"{kind}_vio 1")
                                               .replace(f"{kind}_ws_s ", f"{kind}_ws_s -"))
            self.assess(f"chip_timing_{kind}")
            path.write_text(original)

    def test_limits(self):
        folder = self.reports()
        for label, counter, pin, check in (("slew", "slew", "xpad3/Z", "chip_pad_slew"),
                                           ("slew", "slew", "xpad1/INNER", "chip_timing_limits"),
                                           ("capacitance", "cap", "xpad3/Z", "chip_timing_limits"),
                                           ("fanout", "fanout", "u_core/g/Y", "chip_timing_limits")):
            with self.subTest(label=label, pin=pin):
                (folder / "summary.txt").write_text(SUMMARY.replace(f"{counter}_vio 0", f"{counter}_vio 1"))
                (folder / "limits.rpt").write_text(f"max {label}\nPin Limit Value Slack\n-----\n{pin} 2 5 -3 (VIOLATED)\n")
                msg = self.assess(check)[check].message
                for part in (pin, "limit 2", "5", *(["board load 7 pF"] if pin == "xpad3/Z" else [])):
                    self.assertIn(part, msg)
        (folder / "limits.rpt").write_text("max fanout\nu_core/g/Y 2 5 (VIOLATED)\nu_core/h/Y 1 4 (VIOLATED)\n")
        self.assess(incomplete=True)

    def test_receiver_limit_decides_board_slew(self):
        folder = self.reports()
        (folder / "summary.txt").write_text(SUMMARY.replace("slew_vio 0", "slew_vio 1"))
        for pin in ("xpad3/Z", "PAD3"):
            (folder / "limits.rpt").write_text(f"max slew\nPin Limit Value Slack\n-----\n{pin} 2 5 -3 (VIOLATED)\n")
            for receiver, failed in ((None, True), (4, True), (5, True), (6, False)):
                with self.subTest(pin=pin, receiver=receiver):
                    self.project.io.outputs[0].receiver_max_transition_ns = receiver
                    msg = self.assess(*(["chip_pad_slew"] if failed else []))["chip_pad_slew"].message
                    self.assertIn("xpad3/Z value 5, limit 2, board load 7 pF", msg)
                    self.assertEqual("within the receiver limit: 1 pads" in msg, not failed)
        self.assertIn("set_max_transition 6 [get_ports {PAD3}]", chip.chip_sdc(self.project, FP))

    def test_incomplete(self):
        folder = self.reports()
        for name in ("max.rpt", "annotation.rpt", "summary.txt", "pads.rpt", "limits.rpt"):
            path = folder / name
            body = path.read_text()
            path.write_text("truncated")
            self.assess(incomplete=True)
            path.write_text(body)
        (self.stage / "sta-runs.json").write_text("[]")
        self.assess(incomplete=True)
