"""Project-owned check scripts and check groups.

The scripts are small synthetic ones, run for real by the worker interpreter
through the engine; producer stages, kit files and the external file are
synthetic, so every case runs without the PDK or an EDA tool.
"""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)

import dataclasses
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from chipauto import cli
from chipauto.config import ConfigError, load_project
from chipauto.config.project import PROJECT_CHECK_INPUTS, CheckGroup
from chipauto.runner.execution import StageSpec, execute_stages, sha256_file
from chipauto.runner.results import (
    MINIMUM_REQUIRED_ARTIFACTS, MINIMUM_REQUIRED_CHECKS, Artifact, BuildResult, CheckResult, CheckStatus,
    StageResult, StageStatus,
)
from chipauto.stages.evidence import EvidenceError
from chipauto.signoff.project_checks import (
    KIT_INPUTS, RUN_INPUTS, check_dependencies, command_names, evaluate_groups, evidence_file, parse_report,
    project_check_rows, project_check_stages,
)
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.toolchain import ExternalFile, PdkFile, Tool, Toolchain, ToolchainError, load_toolchain
from test_librelane_target import PROJECT as LIBRELANE_PROJECT
from test_toolchain_cli import toolchain_file

PROJECT = '''schema_version = 1
[project]
name = "demo"
top = "demo"
sources = ["rtl/demo.v"]
include_dirs = ["rtl/include"]
defines = ["DEMO=1"]
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "DEMO0"
mode = "development"
development_identifiers = true
[clock]
port = "clk"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 2.5
uncertainty_ns = 0.0
[reset]
port = "din"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [{ port = "din", min_ns = 0.0, max_ns = 0.0 }]
outputs = [{ port = "q", min_ns = 0.0, max_ns = 0.0, load_pf = 30.0 }]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 1
threads = 1
timeout_seconds = 60
[verification]
required_checks = ["demo.behavior"]
SUITES
'''
CHECK = '''[[verification.project_check]]
id = "gate"
script = "checks/gate.py"
checks = ["demo.first", "demo.second"]
inputs = ["routed.v", "cells_verilog"]
external = ["vendor_model"]
python_path = ["model"]
data = ["formal/demo.sby"]
env = { DEMO_RAM = "1" }
timeout_seconds = 60.0
'''
GROUP = '''[[verification.group]]
id = "demo.behavior"
members = ["demo.first", "demo.second", "rtl_tests"]
'''
SOURCES = {
    "rtl/demo.v": "module demo(input clk, input din, output q); endmodule\n", "rtl/include/demo.vh": "`define DEMO 1\n",
    "checks/gate.py": "raise SystemExit('replaced by each test')\n", "checks/gate_helper.py": "NEVER_STAGED = 1\n",
    "model/demo_model.py": "MODEL = 7\n", "formal/demo.sby": "[options]\nmode bmc\n",
    "pads.toml": "qualification = 'NOT RUN'\n",
}
PRODUCED = {
    "elaboration": {"design.json": "{}\n"},
    "synthesis": {"mapped.v": "module mapped; endmodule\n"},
    "pnr": {"routed.v": "module routed; endmodule\n", "floorplan.json": '{"pads": []}\n'},
    "assembly": {"DEMO0.gds": "layout\n", "DEMO0.cdl": ".SUBCKT chip\n.ENDS\n"},
    "sta": {"sta-runs.json": "[]\n",
            **{f"{corner}/chip.sdf": f"(DELAYFILE {corner})\n" for corner in ("min", "typ", "max")},
            **{f"{corner}/summary.txt": f"clock clk 100.0\ndone 1\n" for corner in ("min", "typ", "max")}},
}
# Writes a good two-row report; a test appends statements that spoil `report` or the directory.
GOOD = '''import json, os, sys
from pathlib import Path
plan = json.loads(Path("check-plan.json").read_text(encoding="utf-8"))
Path("results").mkdir()
Path("results/data.json").write_text("{}", encoding="utf-8")
report = {"schema_version": 1, "checks": [
    {"id": name, "status": "PASS", "message": "as declared", "evidence": ["results/data.json"]}
    for name in plan["checks"]]}
first = report["checks"][0]
'''
WRITE = '\nPath("check-report.json").write_text(json.dumps(report), encoding="utf-8")\n'
SHA = "0" * 64
DERIVED_PROJECT = PROJECT.replace(
    "uncertainty_ns = 0.0\n[reset]",
    'uncertainty_ns = 0.0\nderived_outputs = [{ port = "q", check = "demo.sck_gate" }]\n[reset]')


def write_project(root: Path, verification: str = CHECK + GROUP, template: str = PROJECT) -> Path:
    for relative, text in SOURCES.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8", newline="\n")
    (root / "chip.toml").write_text(template.replace("SUITES", verification), encoding="utf-8")
    return root / "chip.toml"


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto check ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project µ"

    def test_check_and_group_are_resolved_with_every_file_as_a_dependency(self):
        project = load_project(write_project(self.root))
        check = project.project_checks[0]
        self.assertEqual((check.id, check.checks, check.inputs, check.external, check.env, check.timeout_seconds),
                         ("gate", ("demo.first", "demo.second"), ("routed.v", "cells_verilog"), ("vendor_model",),
                          {"DEMO_RAM": "1"}, 60.0))
        self.assertEqual({path.relative_to(project.directory).as_posix() for path in check.files},
                         {"checks/gate.py", "formal/demo.sby", "model/demo_model.py"})
        self.assertTrue(set(check.files) <= set(project.dependencies))
        self.assertEqual(project.check_groups,
                         (CheckGroup("demo.behavior", ("demo.first", "demo.second", "rtl_tests")),))
        self.assertEqual(project_check_rows(project), {"project_gate": ("demo.first", "demo.second")})

    def test_a_project_without_checks_or_groups_has_none(self):
        project = load_project(write_project(self.root, ""))
        self.assertEqual((project.project_checks, project.check_groups, project_check_rows(project)), ((), (), {}))
        self.assertIsNone(evaluate_groups(project, (), self.root))

    def test_derived_output_check_cannot_be_claimed_by_project_check_or_group(self):
        # Synthesis produces every clock.derived_outputs[].check; claiming it must fail naming both.
        with self.assertRaises(ConfigError) as ctx:
            load_project(write_project(
                self.root / "chk",
                CHECK.replace('"demo.second"', '"demo.sck_gate"'),
                template=DERIVED_PROJECT,
            ))
        self.assertIn("demo.sck_gate", str(ctx.exception))
        self.assertIn("synthesis", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            load_project(write_project(
                self.root / "grp",
                GROUP.replace("demo.behavior", "demo.sck_gate").replace(
                    '["demo.first", "demo.second", "rtl_tests"]', '["rtl_tests"]'
                ),
                template=DERIVED_PROJECT,
            ))
        self.assertIn("demo.sck_gate", str(ctx.exception))
        self.assertIn("synthesis", str(ctx.exception))

    def test_synthesis_owns_derived_output_checks_in_cli(self):
        from chipauto.cli import _owned_checks, _with_owned_checks
        project = load_project(write_project(self.root / "own", "", template=DERIVED_PROJECT))
        owners = _owned_checks(project)
        self.assertEqual(owners["synthesis"], ("mapped_netlist", "demo.sck_gate"))
        blocked = StageResult("synthesis", StageStatus.BLOCKED, failed_ancestors=("elaboration",))
        attached = _with_owned_checks(blocked, owners)
        self.assertEqual([(c.id, c.status) for c in attached.checks],
                         [("mapped_netlist", CheckStatus.NOT_RUN), ("demo.sck_gate", CheckStatus.NOT_RUN)])

    def test_unusable_checks_and_groups_are_rejected(self):
        cases = {
            "row outside the project prefix": CHECK.replace('"demo.first"', '"drc"'),
            "bare prefix": CHECK.replace('"demo.first"', '"demo."'),
            "no row": CHECK.replace('["demo.first", "demo.second"]', "[]"),
            "repeated row": CHECK.replace('"demo.second"', '"demo.first"'),
            "row claimed twice": CHECK + CHECK.replace('id = "gate"', 'id = "other"'),
            "repeated id": CHECK + CHECK.replace("demo.", "demo.x_"),
            "invalid id": CHECK.replace('id = "gate"', 'id = "../gate"'),
            "unknown input": CHECK.replace('"routed.v"', '"placed.odb"'),
            "removed sta input": CHECK.replace('"routed.v"', '"chip.v"'),
            "removed timing input": CHECK.replace('"routed.v"', '"timing.json"'),
            "missing script": CHECK.replace("checks/gate.py", "checks/absent.py"),
            "script is not Python": CHECK.replace("checks/gate.py", "formal/demo.sby"),
            "script outside the project": CHECK.replace("checks/gate.py", "../gate.py"),
            "missing data": CHECK.replace("formal/demo.sby", "formal/absent.sby"),
            "missing python path": CHECK.replace('["model"]', '["absent"]'),
            "invalid external id": CHECK.replace('"vendor_model"', '"Vendor/Model"'),
            "invalid tool id": CHECK + 'tools = ["../vvp"]\n',
            "reserved variable": CHECK.replace("DEMO_RAM", "PATH"),
            "no timeout": CHECK.replace("60.0", "0.0"),
            "unknown key": CHECK + "retries = 3\n",
            "group outside the project prefix": CHECK + GROUP.replace("demo.behavior", "lvs"),
            "group posing as a check": CHECK + GROUP.replace("demo.behavior", "demo.first"),
            "repeated group": CHECK + GROUP + GROUP,
            "empty group": CHECK + GROUP.replace('["demo.first", "demo.second", "rtl_tests"]', "[]"),
            "repeated member": CHECK + GROUP.replace('"demo.second"', '"demo.first"'),
            "group inside a group": CHECK + GROUP + GROUP.replace("demo.behavior", "demo.all").replace(
                '"rtl_tests"', '"demo.behavior"'),
            "group with an unknown key": CHECK + GROUP + 'optional = ["drc"]\n',
        }
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                load_project(write_project(self.root, text))

    def test_librelane_projects_are_rejected_with_a_clear_message(self):
        project = load_project(write_project(self.root))
        fake = dataclasses.replace(project, technology="librelane")
        with self.assertRaisesRegex(ConfigError, "only for the scl_c1d target"):
            project_check_stages(fake, None, None, self.root)  # type: ignore[arg-type]

    def test_librelane_loader_rejects_the_tables(self):
        from chipauto.targets.librelane.project import ProjectError, load_project as load_librelane_project
        root = self.root / "librelane"
        (root / "rtl").mkdir(parents=True)
        (root / "tb").mkdir()
        (root / "rtl/counter.v").write_text("module counter; endmodule\n", encoding="utf-8")
        (root / "tb/tb.v").write_text("module tb; endmodule\n", encoding="utf-8")
        for label, tables in (("project_check", '[[verification.project_check]]\nid = "gate"\n'),
                              ("group", '[[verification.group]]\nid = "t.all"\n')):
            with self.subTest(table=label):
                (root / "chip.toml").write_text(LIBRELANE_PROJECT + tables, encoding="utf-8")
                with self.assertRaisesRegex(ProjectError, "unknown keys: " + label):
                    load_librelane_project(root / "chip.toml")


class ExternalFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto external ")
        self.addCleanup(self.temp.cleanup)
        self.path = toolchain_file(Path(self.temp.name))
        self.base = self.path.read_text(encoding="utf-8")

    def load(self, *rows: str) -> Toolchain:
        self.path.write_text(self.base + "".join("[[external]]\n" + row for row in rows), encoding="utf-8")
        return load_toolchain(self.path)

    def test_external_files_are_resolved_beside_the_toolchain_and_reported(self):
        self.assertEqual(self.load().external, ())
        self.assertNotIn("external", self.load().to_dict())
        toolchain = self.load(f'id = "vendor_model"\npath = "vendor/model.v"\nsha256 = "{SHA}"\n')
        expected = (self.path.parent / "vendor/model.v").resolve()
        self.assertEqual(toolchain.external_file("vendor_model"), ExternalFile("vendor_model", expected, SHA))
        self.assertEqual(toolchain.to_dict()["external"],
                         [{"id": "vendor_model", "path": str(expected), "sha256": SHA}])

    def test_malformed_external_rows_are_rejected(self):
        row = f'id = "vendor_model"\npath = "model.v"\nsha256 = "{SHA}"\n'
        cases = {"duplicate id": (row, row), "invalid id": (row.replace("vendor_model", "Vendor Model"),),
                 "short hash": (row.replace(SHA, "00"),), "no path": (row.replace('path = "model.v"\n', ""),),
                 "unknown key": (row + 'license = "x"\n',)}
        for label, rows in cases.items():
            with self.subTest(label), self.assertRaises(ToolchainError):
                self.load(*rows)
        self.path.write_text('external = "x"\n' + self.base, encoding="utf-8")
        with self.assertRaises(ToolchainError):
            load_toolchain(self.path)


class ReportTests(unittest.TestCase):
    ROW = {"id": "demo.first", "status": "PASS", "message": "ok", "evidence": ["a"]}
    EXPECTED = ("demo.first",)

    def parse(self, *rows, **top):
        return parse_report(json.dumps({"schema_version": 1, "checks": list(rows), **top}), self.EXPECTED)

    def test_rows_come_back_in_declared_order_with_scalar_metrics(self):
        metrics = {"count": 45, "ratio": 0.5, "name": "x", "flag": True, "none": None}
        rows = parse_report(json.dumps({"schema_version": 1, "checks": [
            dict(self.ROW, id="b", status="FAIL"), dict(self.ROW, id="a", message=" two\n lines ", metrics=metrics)]}),
            ("a", "b"))
        self.assertEqual([(row["id"], row["status"], row["message"]) for row in rows],
                         [("a", "PASS", "two lines"), ("b", "FAIL", "ok")])
        self.assertEqual((rows[0]["metrics"], rows[1]["metrics"]), (metrics, {}))

    def test_every_contract_violation_is_refused(self):
        row = self.ROW
        without = lambda key: {k: v for k, v in row.items() if k != key}
        cases = {
            "no row": (), "extra row": (row, dict(row, id="demo.other")), "repeated row": (row, row),
            "row is not an object": ("demo.first",), "unhashable id": (dict(row, id=["demo.first"]),),
            "NOT RUN status": (dict(row, status="NOT RUN"),), "lower-case status": (dict(row, status="pass"),),
            "boolean status": (dict(row, status=True),),
            "empty message": (dict(row, message=" \n"),), "message is not text": (dict(row, message=1),),
            "no evidence": (dict(row, evidence=[]),), "evidence is not a list": (dict(row, evidence="a"),),
            "evidence is not text": (dict(row, evidence=[1]),), "unknown key": (dict(row, waived=True),),
            "metrics list": (dict(row, metrics=[1]),), "nested metric": (dict(row, metrics={"a": {"b": 1}}),),
            "array metric": (dict(row, metrics={"a": [1]}),),
            **{f"missing {key}": (without(key),) for key in row},
        }
        for label, rows in cases.items():
            with self.subTest(label), self.assertRaises(EvidenceError):
                self.parse(*rows)
        for label, top in {"wrong schema": {"schema_version": 2}, "boolean schema": {"schema_version": True},
                           "unknown top key": {"waivers": []}, "checks is an object": {"checks": {}}}.items():
            with self.subTest(label), self.assertRaises(EvidenceError):
                self.parse(row, **top)

    def test_text_that_is_not_strict_json_is_refused(self):
        good = json.dumps({"schema_version": 1, "checks": [dict(self.ROW, metrics={"a": 1})]})
        self.assertEqual(len(parse_report(good, self.EXPECTED)), 1)
        for label, text in {
            "empty": "", "truncated": good[:-3], "not an object": "[]", "NaN": good.replace('"a": 1', '"a": NaN'),
            "overflowing number": good.replace('"a": 1', '"a": 1e999'),
            "repeated key": good.replace('"status": "PASS"', '"status": "FAIL", "status": "PASS"'),
        }.items():
            with self.subTest(label), self.assertRaises(EvidenceError):
                parse_report(text, self.EXPECTED)

    def test_evidence_paths_stay_inside_the_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory) / "stage"
            (stage / "results").mkdir(parents=True)
            (stage / "results/a.log").write_text("x", encoding="utf-8")
            (stage / "empty.log").touch()
            outside = Path(directory) / "outside.log"
            outside.write_text("x", encoding="utf-8")
            self.assertEqual(evidence_file(stage, "results/a.log", "row"), stage / "results/a.log")
            for name in ("", "absent.log", "empty.log", "results", "../outside.log", "results/../../outside.log",
                         "..\\outside.log", str(outside), "/etc/hostname", "C:\\outside.log", "C:outside.log"):
                with self.subTest(name), self.assertRaises(EvidenceError):
                    evidence_file(stage, name, "row")


class StageTests(unittest.TestCase):
    """Real scripts run through the engine on recorded producer files."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto check ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "space µ"
        self.kit = self.root / "kit"
        self.kit.mkdir(parents=True)
        for name in KIT_INPUTS:
            (self.kit / name).write_text(f"synthetic {name}\n", encoding="utf-8")
        self.vendor = self.root / "vendor/model.v"
        self.vendor.parent.mkdir()
        self.vendor.write_text("module vendor; endmodule\n", encoding="utf-8")
        executable = Path(sys.executable).resolve()
        self.python = Tool("worker_python", executable, ("--version",), "Python", sha256_file(executable),
                           Path(sys.executable) if Path(sys.executable) != executable else None)
        self.toolchain = Toolchain(
            self.root / "toolchain.toml", (self.python,), self.kit,
            tuple(PdkFile(name, self.kit / name, sha256_file(self.kit / name)) for name in KIT_INPUTS), {}, {},
            (ExternalFile("vendor_model", self.vendor, sha256_file(self.vendor)),))
        self.profile = load_profile()
        self.count = 0

    def start(self, script: str, verification: str = CHECK + GROUP, template: str = PROJECT):
        """A fresh run of the project with this check script."""
        self.count += 1
        path = write_project(self.root / f"project{self.count}", verification, template)
        (path.parent / "checks/gate.py").write_text(script, encoding="utf-8", newline="\n")
        self.project = load_project(path)
        self.run = self.project.build_root / "run-20261228T000000.000000Z-000000000000"
        self.run.mkdir(parents=True)
        cli.snapshot_project(self.project, self.run)
        self.done = []
        for stage, items in PRODUCED.items():
            directory = self.run / "stages" / stage
            directory.mkdir(parents=True)
            for name, text in items.items():
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8", newline="")
            self.done.append(StageResult(stage, StageStatus.SUCCEEDED, artifacts=tuple(
                Artifact(f"stages/{stage}/{name}", sha256_file(directory / name)) for name in items)))
        self.assembled_from()
        self.record()

    def assembled_from(self, **changed):
        rows = [{"id": f"pnr.stages/pnr/{name}", "sha256": changed.get(
            name.split(".")[0], sha256_file(self.run / "stages/pnr" / name))} for name in PRODUCED["pnr"]]
        (self.run / "stages/assembly/stage-input.json").write_text(json.dumps({"inputs": rows}), encoding="utf-8")

    def record(self):
        (self.run / "execution.json").write_text(json.dumps({"stages": [
            {"id": s.id, "status": s.status.value, "failure_kind": s.failure_kind,
             "artifacts": [dataclasses.asdict(a) for a in s.artifacts]} for s in self.done]}), encoding="utf-8")

    def execute(self, toolchain=None):
        specs = project_check_stages(self.project, self.profile, toolchain or self.toolchain, self.run)
        self.directory = self.run / "stages/project_gate"
        with mock.patch.dict(cli.STAGE_CHECKS, project_check_rows(self.project)):
            return cli._with_owned_checks(execute_stages(self.run, specs, existing_stages=self.done).stages[0])

    def script(self, extra: str = "", verification: str = CHECK + GROUP, toolchain=None, template: str = PROJECT):
        self.start(GOOD + extra + WRITE, verification, template)
        return self.execute(toolchain)

    def assert_no_verdict(self, stage, reason: str):
        self.assertEqual((stage.status, stage.failure_kind), (StageStatus.FAILED, "infrastructure"))
        self.assertEqual([(c.id, c.status) for c in stage.checks],
                         [("demo.first", CheckStatus.NOT_RUN), ("demo.second", CheckStatus.NOT_RUN)])
        for check in stage.checks:
            self.assertIn(reason, check.message)

    def test_passing_script_gets_its_plan_and_hashes_everything_it_judged(self):
        stage = self.script()
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])
        self.assertEqual([(c.id, c.status) for c in stage.checks],
                         [("demo.first", CheckStatus.PASS), ("demo.second", CheckStatus.PASS)])
        plan = json.loads((self.directory / "check-plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan, {
            "schema_version": 1, "id": "gate", "project": "demo", "top": "demo",
            "checks": ["demo.first", "demo.second"], "threads": 1, "seed": 1,
            "clock": {"port": "clk", "period_ns": 100.0, "waveform_ns": [0.0, 50.0]},
            "rtl": ["project/rtl/demo.v"], "include_dirs": ["project/rtl/include"], "defines": ["DEMO=1"],
            "parameters": {}, "inputs": {"routed.v": "inputs/routed.v", "cells_verilog": "inputs/cells.v"},
            "data": {"formal/demo.sby": "project/formal/demo.sby"}, "external": {"vendor_model": "external/model.v"},
            "tools": {}})
        for group in (plan["rtl"], plan["inputs"].values(), plan["data"].values(), plan["external"].values()):
            for name in group:
                self.assertTrue((self.directory / name).is_file(), name)
        self.assertTrue((self.directory / "project/rtl/include/demo.vh").is_file())
        self.assertFalse((self.directory / "project/checks/gate_helper.py").exists())
        check = stage.checks[0]
        self.assertEqual(check.input_hashes, {
            "script": sha256_file(self.project.directory / "checks/gate.py"),
            "project/rtl/demo.v": sha256_file(self.project.directory / "rtl/demo.v"),
            "project/checks/gate.py": sha256_file(self.project.directory / "checks/gate.py"),
            "project/formal/demo.sby": sha256_file(self.project.directory / "formal/demo.sby"),
            "project/model/demo_model.py": sha256_file(self.project.directory / "model/demo_model.py"),
            "project/rtl/include/demo.vh": sha256_file(self.project.directory / "rtl/include/demo.vh"),
            "routed.v": sha256_file(self.run / "stages/pnr/routed.v"),
            "inputs/routed.v": sha256_file(self.run / "stages/pnr/routed.v"),
            "cells_verilog": sha256_file(self.kit / "cells_verilog"),
            "inputs/cells.v": sha256_file(self.kit / "cells_verilog"),
            "external.vendor_model": sha256_file(self.vendor),
            "external/model.v": sha256_file(self.vendor)})
        evidence = {Path(a.path.replace("\\", "/")).name for a in check.evidence}
        self.assertEqual(evidence, {"data.json", "check-report.json", "check-record.json"})
        self.assertTrue(set(check.evidence) <= set(stage.artifacts))
        envelope = json.loads((self.directory / "stage-input.json").read_text(encoding="utf-8"))
        self.assertIn({"id": "external.vendor_model", "path": "external/model.v", "sha256": sha256_file(self.vendor),
                       "bytes": self.vendor.stat().st_size}, envelope["inputs"])

    def test_script_runs_with_only_its_own_environment_and_paths(self):
        with mock.patch.dict(os.environ, {"DEMO_LEAK": "1", "PYTHONPATH": str(self.root)}):
            stage = self.script('''
import demo_model
assert demo_model.MODEL == 7
assert __name__ == "__main__" and sys.argv == [__file__]
here = Path.cwd()
assert [Path(p) for p in sys.path[:2]] == [here / "project/checks", here / "project/model"], sys.path
assert str(here) not in sys.path and "" not in sys.path
Path("results/env.json").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
''')
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])
        seen = json.loads((self.directory / "results/env.json").read_text(encoding="utf-8"))
        self.assertEqual((seen["DEMO_RAM"], seen["HOME"]), ("1", str(self.directory / "home")))
        self.assertFalse({"DEMO_LEAK", "PYTHONPATH"} & set(seen))
        self.assertEqual(seen["PATH"].split(os.pathsep)[0], str(self.directory / "bin"))
        if os.name != "nt":
            self.assertEqual(seen["PATH"], f"{self.directory / 'bin'}:/usr/bin:/bin")

    def test_a_failed_row_is_a_design_failure_and_keeps_the_other_verdict(self):
        stage = self.script('first.update(status="FAIL", message="2 of 45 differ", metrics={"flops": 45})')
        self.assertEqual((stage.status, stage.failure_kind), (StageStatus.FAILED, "design"))
        self.assertEqual([c.status for c in stage.checks], [CheckStatus.FAIL, CheckStatus.PASS])
        self.assertEqual(stage.checks[0].message, "2 of 45 differ")

    def test_any_violation_leaves_every_row_without_a_verdict(self):
        cases = {
            "missing row": ('report["checks"].pop()', "lacks demo.second"),
            "extra row": ('report["checks"].append(dict(first, id="demo.third"))', "undeclared row 'demo.third'"),
            "engine row": ('report["checks"].append(dict(first, id="drc"))', "undeclared row 'drc'"),
            "repeated row": ('report["checks"].append(first)', "repeats row demo.first"),
            "bad status": ('first["status"] = "WARN"', "neither PASS nor FAIL"),
            "failure beside a violation": ('first["status"] = "FAIL"; report["checks"][1]["status"] = ""',
                                           "neither PASS nor FAIL"),
            "empty message": ('first["message"] = ""', "message is empty"),
            "no evidence": ('first["evidence"] = []', "at least one file"),
            "missing evidence": ('first["evidence"].append("results/none.json")', "missing or empty"),
            "empty evidence": ('Path("e").touch(); first["evidence"] = ["e"]', "missing or empty"),
            "escaping evidence": ('first["evidence"] = ["../pnr/routed.v"]', "not a relative path inside"),
            "nested metric": ('first["metrics"] = {"a": [1]}', "not a finite JSON scalar"),
            "infinite metric": ('first["metrics"] = {"a": float("inf")}', "Infinity"),
            "changed input": ('Path("inputs/routed.v").write_text("x")', "inputs/routed.v changed"),
            "removed input": ('Path("inputs/cells.v").unlink()', "inputs/cells.v changed"),
            "changed RTL": ('Path("project/rtl/demo.v").write_text("x")', "project/rtl/demo.v changed"),
            "changed module": ('Path("project/model/demo_model.py").write_text("x")', "demo_model.py changed"),
            "changed external file": ('Path("external/model.v").write_text("x")', "external/model.v changed"),
            "changed plan": ('Path("check-plan.json").write_text("{}")', "check-plan.json changed"),
            "changed runner": ('Path("check_runner.py").write_text("x")', "check_runner.py changed"),
            "rewritten record": ('p = Path("check-record.json"); p.write_text(p.read_text() + " ")', "staging record"),
        }
        for label, (extra, reason) in cases.items():
            with self.subTest(label):
                self.assert_no_verdict(self.script("\n" + extra), reason)

    def test_evidence_must_include_a_file_written_by_the_script(self):
        # Staged inputs alone do not count, even through a hardlink copy.
        self.assert_no_verdict(self.script('''
import os
try:
    os.link("inputs/routed.v", "results/routed_copy.v")
    copied = "results/routed_copy.v"
except OSError:
    copied = "inputs/routed.v"
first["evidence"] = ["inputs/routed.v"]
report["checks"][1]["evidence"] = [copied]
'''), "no evidence file written by the script")
        # Staged files may still be listed alongside a script-written file.
        stage = self.script('first["evidence"].append("inputs/routed.v")')
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])

    def test_tool_programs_are_rehashed_when_assessing(self):
        tool_path = self.root / "fakebin" / "mytool"
        tool_path.parent.mkdir(parents=True, exist_ok=True)
        tool_path.write_text("synthetic tool v1\n", encoding="utf-8")
        companion = tool_path.with_name("mytool-smtbmc")
        companion.write_text("synthetic companion v1\n", encoding="utf-8")
        for label, target in (("tool", tool_path), ("companion", companion)):
            with self.subTest(program=label):
                tool_path.write_text("synthetic tool v1\n", encoding="utf-8")
                companion.write_text("synthetic companion v1\n", encoding="utf-8")
                tool_path.chmod(0o755)
                companion.chmod(0o755)
                tool = Tool("mytool", tool_path.resolve(), ("--version",), "x", sha256_file(tool_path))
                toolchain = dataclasses.replace(self.toolchain, tools=(tool,))
                extra = f"\nPath({str(target)!r}).write_text('tampered\\n', encoding='utf-8')\n"
                stage = self.script(extra, CHECK + 'tools = ["mytool"]\n', toolchain)
                self.assert_no_verdict(stage, f"{target.name} program changed")

    def test_scripts_that_reach_no_verdict(self):
        cases = {
            "raises": (GOOD + WRITE + 'raise RuntimeError("solver returned unknown")', "solver returned unknown"),
            "nonzero exit after a good report": (GOOD + WRITE + "sys.exit(3)", "check script exited 3"),
            "no report": (GOOD, "check report: evidence 'check-report.json' is missing"),
            "empty report": (GOOD + 'Path("check-report.json").touch()', "missing or empty"),
            "truncated report": (GOOD + 'Path("check-report.json").write_text(json.dumps(report)[:-9])', "not JSON"),
            "report is not UTF-8": (GOOD + 'Path("check-report.json").write_bytes(bytes([255]))', "unusable"),
            "syntax error": ("def broken(:\n", "SyntaxError"),
        }
        for label, (script, reason) in cases.items():
            with self.subTest(label):
                self.start(script)
                self.assert_no_verdict(self.execute(), reason)

    def test_a_timeout_supports_no_verdict(self):
        self.start(GOOD + WRITE + "import time; time.sleep(60)", CHECK.replace("60.0", "3.0"))
        self.assert_no_verdict(self.execute(), "timed out")

    @unittest.skipIf(os.name == "nt", "creating a symbolic link needs a privilege on Windows")
    def test_evidence_and_report_links_may_not_leave_the_stage(self):
        self.assert_no_verdict(
            self.script('\nos.symlink("../../pnr/routed.v", "link.v"); first["evidence"] = ["link.v"]'),
            "leads outside the stage")
        self.start(GOOD + 'Path("../elsewhere.json").write_text(json.dumps(report))\n'
                          'os.symlink("../elsewhere.json", "check-report.json")')
        self.assert_no_verdict(self.execute(), "leads outside the stage")

    def test_unconfigured_or_changed_resources_are_named(self):
        cases = {
            "tool": (CHECK + 'tools = ["prover"]\n', self.toolchain, "configures no tool 'prover'"),
            "external file": (CHECK, dataclasses.replace(self.toolchain, external=()),
                              "configures no external file 'vendor_model'"),
            "kit file": (CHECK, dataclasses.replace(self.toolchain, files=()),
                         "configures no kit file 'cells_verilog'"),
            "tool fingerprint": (CHECK + 'tools = ["worker_python"]\n', dataclasses.replace(
                self.toolchain, tools=(dataclasses.replace(self.python, sha256=SHA),)), "fingerprint drift"),
            "external fingerprint": (CHECK, dataclasses.replace(
                self.toolchain, external=(ExternalFile("vendor_model", self.vendor, SHA),)), "fingerprint drift"),
            "missing external file": (CHECK, dataclasses.replace(
                self.toolchain, external=(ExternalFile("vendor_model", self.root / "gone.v", SHA),)), "gone.v"),
            "kit fingerprint": (CHECK, dataclasses.replace(
                self.toolchain, files=(PdkFile("cells_verilog", self.kit / "cells_verilog", SHA),)),
                "fingerprint drift"),
        }
        for label, (verification, toolchain, reason) in cases.items():
            with self.subTest(label):
                self.assert_no_verdict(self.script("", verification, toolchain), reason)

    def test_changed_snapshot_or_producer_files_stop_the_script(self):
        self.start(GOOD + WRITE)
        (self.run / "inputs/project/checks/gate.py").write_text("print()", encoding="utf-8")
        self.assert_no_verdict(self.execute(), "snapshot hash mismatch")
        self.start(GOOD + WRITE)
        (self.run / "stages/pnr/routed.v").write_text("changed", encoding="utf-8")
        self.assert_no_verdict(self.execute(), "hash mismatch")

    def test_every_input_name_is_staged_and_core_files_must_match_the_assembled_chip(self):
        every = CHECK.replace('["routed.v", "cells_verilog"]', json.dumps(list(PROJECT_CHECK_INPUTS)))
        stage = self.script("", every)
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])
        inputs = json.loads((self.directory / "check-plan.json").read_text(encoding="utf-8"))["inputs"]
        self.assertEqual(set(inputs), set(PROJECT_CHECK_INPUTS))
        self.assertEqual((inputs["chip.gds"], inputs["sdf_min"], inputs["sta_runs.json"],
                          inputs["sta_summary_typ"], inputs["pads_max_lib"]),
                         ("inputs/chip.gds", "inputs/chip_min.sdf", "inputs/sta-runs.json",
                          "inputs/summary_typ.txt", "inputs/pads_max.lib"))
        self.assertEqual((self.directory / "inputs/chip.gds").read_text(encoding="utf-8"), "layout\n")
        self.assertEqual((self.directory / "inputs/chip_typ.sdf").read_text(encoding="utf-8"), "(DELAYFILE typ)\n")
        for changed in ("routed", "floorplan"):
            with self.subTest(changed):
                self.start(GOOD + WRITE, every)
                self.assembled_from(**{changed: SHA})
                self.assert_no_verdict(self.execute(), f"was not built from this {changed}")

    def test_blocked_stage_names_its_ancestor_on_every_row(self):
        self.start(GOOD + WRITE)
        self.done[2] = StageResult("pnr", StageStatus.FAILED, failure_kind="infrastructure")
        self.record()
        stage = self.execute()
        self.assertEqual((stage.status, stage.failed_ancestors), (StageStatus.BLOCKED, ("pnr",)))
        self.assertEqual([(c.id, c.status, c.message) for c in stage.checks],
                         [(name, CheckStatus.NOT_RUN, "blocked by pnr") for name in ("demo.first", "demo.second")])

    def test_dependencies_follow_from_the_inputs(self):
        self.assertEqual(set(RUN_INPUTS) | set(KIT_INPUTS), set(PROJECT_CHECK_INPUTS))
        check = load_project(write_project(self.root / "deps")).project_checks[0]
        for inputs, expected in {
            (): ("elaboration",), ("design.json", "cells_verilog", "core_min_lib"): ("elaboration",),
            ("mapped.v",): ("elaboration", "synthesis"), ("routed.v",): ("elaboration", "pnr"),
            ("chip.gds",): ("elaboration", "assembly"), ("chip.cdl",): ("elaboration", "assembly"),
            ("floorplan.json", "chip.gds"): ("elaboration", "pnr", "assembly"),
            ("sdf_typ",): ("elaboration", "sta"), ("sta_runs.json",): ("elaboration", "sta"),
            ("sta_summary_max",): ("elaboration", "sta"),
            ("sta_runs.json", "mapped.v"): ("elaboration", "synthesis", "sta"),
            ("routed.v", "sdf_max"): ("elaboration", "pnr", "assembly", "sta"),
        }.items():
            with self.subTest(inputs):
                self.assertEqual(check_dependencies(dataclasses.replace(check, inputs=inputs)), expected)

    def test_sta_design_failure_runs_project_check_and_records_provenance(self):
        sta_check = CHECK.replace('inputs = ["routed.v", "cells_verilog"]', 'inputs = ["sdf_max"]')
        self.start(GOOD + WRITE, sta_check + GROUP)
        sta_idx = next(i for i, s in enumerate(self.done) if s.id == "sta")
        sta_stage = self.done[sta_idx]
        sdf_art = next(a for a in sta_stage.artifacts if a.path.endswith("max/chip.sdf"))
        self.done[sta_idx] = StageResult(
            "sta",
            StageStatus.FAILED,
            failure_kind="design",
            artifacts=sta_stage.artifacts,
            checks=(CheckResult("parasitic_validation", CheckStatus.FAIL, evidence=(sdf_art,),
                                input_hashes={"raw": sdf_art.sha256}),),
        )
        self.record()
        stage = self.execute()
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, stage.error)
        self.assertEqual(stage.failed_ancestors, ("sta",))
        self.assertEqual([(c.id, c.status) for c in stage.checks],
                         [("demo.first", CheckStatus.PASS), ("demo.second", CheckStatus.PASS)])
        self.assertEqual(sha256_file(self.directory / "inputs/chip_max.sdf"), sdf_art.sha256)
        base = StageResult(
            "base", StageStatus.SUCCEEDED,
            checks=tuple(CheckResult(cid, CheckStatus.PASS, evidence=(sdf_art,), input_hashes={"x": sdf_art.sha256})
                         for cid in MINIMUM_REQUIRED_CHECKS if cid not in {"parasitic_validation", "rtl_tests"}),
            artifacts=tuple(Artifact(p, sdf_art.sha256) for p in MINIMUM_REQUIRED_ARTIFACTS),
        )
        rtl = StageResult("rtl_tests", StageStatus.SUCCEEDED,
                          checks=(CheckResult("rtl_tests", CheckStatus.PASS, evidence=(sdf_art,),
                                              input_hashes={"x": sdf_art.sha256}),))
        group = evaluate_groups(self.project, (base, rtl, self.done[sta_idx], stage), self.run)
        self.assertEqual(group.status, StageStatus.SUCCEEDED)
        self.assertEqual(group.checks[0].status, CheckStatus.PASS)
        self.assertEqual(group.failed_ancestors, ("sta",))
        result_dict = BuildResult((base, rtl, self.done[sta_idx], stage, group),
                                  required_checks=("demo.behavior",)).to_dict()
        self.assertEqual(result_dict["exit_code"], 1)
        recorded = {s["id"]: s for s in result_dict["stages"]}
        self.assertEqual(recorded["project_gate"]["failed_ancestors"], ["sta"])
        self.assertEqual(recorded["check_groups"]["failed_ancestors"], ["sta"])

        # Case 2: group judges a failing diagnostic-STA member as FAIL, not blocked
        self.start(GOOD.replace('"PASS"', '"FAIL"', 1) + WRITE, sta_check + GROUP)
        sta_idx = next(i for i, s in enumerate(self.done) if s.id == "sta")
        sta_stage = self.done[sta_idx]
        sdf_art = next(a for a in sta_stage.artifacts if a.path.endswith("max/chip.sdf"))
        self.done[sta_idx] = StageResult(
            "sta",
            StageStatus.FAILED,
            failure_kind="design",
            artifacts=sta_stage.artifacts,
            checks=(CheckResult("parasitic_validation", CheckStatus.FAIL, evidence=(sdf_art,),
                                input_hashes={"raw": sdf_art.sha256}),),
        )
        self.record()
        fail_stage = self.execute()
        self.assertEqual((fail_stage.status, fail_stage.failure_kind), (StageStatus.FAILED, "design"))
        self.assertEqual(fail_stage.failed_ancestors, ("sta",))
        group_fail = evaluate_groups(self.project, (base, rtl, self.done[sta_idx], fail_stage), self.run)
        self.assertEqual((group_fail.status, group_fail.failure_kind), (StageStatus.FAILED, "design"))
        self.assertEqual(group_fail.checks[0].status, CheckStatus.FAIL)
        self.assertEqual(group_fail.failed_ancestors, ("sta", "project_gate"))

        # Case 3: sta infrastructure failure still blocks the project check
        self.start(GOOD + WRITE, sta_check + GROUP)
        sta_idx = next(i for i, s in enumerate(self.done) if s.id == "sta")
        self.done[sta_idx] = StageResult("sta", StageStatus.FAILED, failure_kind="infrastructure")
        self.record()
        blocked = self.execute()
        self.assertEqual((blocked.status, blocked.failed_ancestors), (StageStatus.BLOCKED, ("sta",)))
        self.assertEqual([c.status for c in blocked.checks], [CheckStatus.NOT_RUN, CheckStatus.NOT_RUN])

        # Case 4: tampered STA SDF after sta design failure fails prepare as infrastructure (exit 2)
        self.start(GOOD + WRITE, sta_check + GROUP)
        sta_idx = next(i for i, s in enumerate(self.done) if s.id == "sta")
        sta_stage = self.done[sta_idx]
        sdf_art = next(a for a in sta_stage.artifacts if a.path.endswith("max/chip.sdf"))
        self.done[sta_idx] = StageResult(
            "sta",
            StageStatus.FAILED,
            failure_kind="design",
            artifacts=sta_stage.artifacts,
            checks=(CheckResult("parasitic_validation", CheckStatus.FAIL, evidence=(sdf_art,),
                                input_hashes={"raw": sdf_art.sha256}),),
        )
        self.record()
        (self.run / "stages/sta/max/chip.sdf").write_text("tampered\n", encoding="utf-8")
        tampered = self.execute()
        self.assertEqual((tampered.status, tampered.failure_kind), (StageStatus.FAILED, "infrastructure"))
        self.assertEqual([c.status for c in tampered.checks], [CheckStatus.NOT_RUN, CheckStatus.NOT_RUN])

    def test_declared_tools_run_by_name_and_undeclared_ones_are_refused(self):
        other = dataclasses.replace(self.python, name="other_tool")
        toolchain = dataclasses.replace(self.toolchain, tools=(self.python, other))
        stage = self.script('''
import shutil, subprocess
def run(command):
    return subprocess.run([command, "-c", "print(6 * 7)"], capture_output=True, text=True)
assert run(plan["tools"]["worker_python"]).stdout.strip() == "42"
assert run(shutil.which("worker_python")).stdout.strip() == "42"
refused = run(shutil.which("other_tool"))
assert refused.returncode == 127 and "other_tool is not declared" in refused.stderr, refused
assert list(plan["tools"]) == ["worker_python"]
''', CHECK + 'tools = ["worker_python"]\n', toolchain)
        self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])
        envelope = json.loads((self.directory / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual([row["id"] for row in envelope["tools"]], ["worker_python"])
        self.assert_no_verdict(self.script('''
for path in Path("bin").iterdir():
    path.unlink()
    path.write_text("x")
''', CHECK + 'tools = ["worker_python"]\n', toolchain), "changed while the script ran")

    def test_formal_yosys_takes_the_common_name_only_when_it_is_free(self):
        tools = {}
        for name, folder in (("yosys", "plain"), ("formal_yosys", "formal"), ("sby", "sby")):
            path = self.root / folder / ("sby" if name == "sby" else "yosys")
            path.parent.mkdir()
            for program in (path, *((path.with_name("yosys-smtbmc"),) if name != "sby" else ())):
                program.write_text(f"#!/bin/sh\necho {folder}\n", encoding="utf-8", newline="\n")
                program.chmod(0o755)
            tools[name] = Tool(name, path.resolve(), ("-V",), "x", sha256_file(path))

        def meaning(*names):
            return {command: (tool, program.parent.name)
                    for command, (tool, program) in command_names([tools[name] for name in names]).items()}
        self.assertEqual(meaning("formal_yosys", "sby"), {
            "formal_yosys": ("formal_yosys", "formal"), "yosys": ("formal_yosys", "formal"),
            "yosys-smtbmc": ("formal_yosys", "formal"), "sby": ("sby", "sby")})
        both = {"formal_yosys": ("formal_yosys", "formal"), "yosys": ("yosys", "plain"),
                "yosys-smtbmc": ("yosys", "plain")}
        self.assertEqual(meaning("formal_yosys", "yosys"), both)
        self.assertEqual(meaning("yosys", "formal_yosys"), both)
        self.assertEqual(meaning("sby"), {"sby": ("sby", "sby")})
        if os.name == "nt":
            return  # the synthetic programs are shell scripts
        toolchain = dataclasses.replace(self.toolchain, tools=tuple(tools.values()))
        for declared, expected in ((["formal_yosys"], "formal formal"), (["formal_yosys", "yosys"], "plain plain")):
            stage = self.script(f'''
import subprocess
said = subprocess.run("echo $(yosys) $(yosys-smtbmc)", shell=True, capture_output=True, text=True).stdout.strip()
assert said == "{expected}", said
''', CHECK + f"tools = {json.dumps(declared)}\n", toolchain)
            self.assertEqual(stage.status, StageStatus.SUCCEEDED, [c.message for c in stage.checks])


class GroupTests(unittest.TestCase):
    """Group outcomes and the exit code of the build that contains them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto group ")
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name) / "run"
        self.run.mkdir()
        (self.run / "proof.json").write_text("{}", encoding="utf-8")
        self.proof = Artifact("proof.json", sha256_file(self.run / "proof.json"))
        self.project = load_project(write_project(Path(self.temp.name) / "project"))

    def row(self, name, status="PASS"):
        judged = status in ("PASS", "FAIL", "WARN")
        return CheckResult(name, CheckStatus(status), evidence=(self.proof,) if judged else (),
                           input_hashes={"input": SHA} if judged else {})

    def stage(self, name, status, *rows, kind=None, ancestors=()):
        return StageResult(name, StageStatus(status), checks=tuple(self.row(*row) for row in rows), failure_kind=kind,
                           failed_ancestors=tuple(ancestors))

    def build(self, *stages, groups=None):
        """The group stage, and the exit code of an otherwise complete build around it."""
        project = self.project if groups is None else dataclasses.replace(self.project, check_groups=tuple(
            CheckGroup(name, members) for name, members in groups.items()))
        reported = {check.id for stage in stages for check in stage.checks}
        base = StageResult("base", StageStatus.SUCCEEDED, checks=tuple(
            self.row(name) for name in MINIMUM_REQUIRED_CHECKS if name not in reported),
            artifacts=tuple(Artifact(path, SHA) for path in MINIMUM_REQUIRED_ARTIFACTS))
        stages = (base, *stages)
        group = evaluate_groups(project, stages, self.run)
        required = tuple(item.id for item in project.check_groups)
        return group, BuildResult((*stages, group), required_checks=required).exit_code

    def outcome(self, group):
        return group.status.value, group.failure_kind, {check.id: check.status.value for check in group.checks}

    def test_all_members_passed(self):
        group, code = self.build(self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second",)))
        self.assertEqual((self.outcome(group), code), (("succeeded", None, {"demo.behavior": "PASS"}), 0))
        self.assertEqual(group.artifacts[0].sha256, sha256_file(self.run / "check-groups.json"))
        self.assertEqual(group.checks[0].evidence, group.artifacts)
        self.assertEqual(set(group.checks[0].input_hashes),
                         {f"{name}:proof.json" for name in ("demo.first", "demo.second", "rtl_tests")})
        report = json.loads((self.run / "check-groups.json").read_text(encoding="utf-8"))["groups"][0]
        self.assertEqual((report["id"], report["status"]), ("demo.behavior", "PASS"))
        self.assertEqual(report["members"][0], {"id": "demo.first", "status": "PASS", "stage": "project_gate",
                                                "evidence": [dataclasses.asdict(self.proof)]})

    def test_a_failed_member_fails_the_group(self):
        group, code = self.build(
            self.stage("project_gate", "failed", ("demo.first", "FAIL"), ("demo.second",), kind="design"))
        self.assertEqual((self.outcome(group), code), (("failed", "design", {"demo.behavior": "FAIL"}), 1))
        self.assertIn("1 of 3 member checks failed: demo.first", group.checks[0].message)
        self.assertEqual(group.failed_ancestors, ("project_gate",))

    def test_a_failure_outside_the_group_does_not_touch_it(self):
        group, code = self.build(self.stage("timing", "failed", ("timing_hold", "FAIL"), kind="design"),
                                 self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second",)))
        self.assertEqual((self.outcome(group), code), (("succeeded", None, {"demo.behavior": "PASS"}), 1))

    def test_a_member_blocked_behind_a_design_failure_stays_attributable(self):
        blocked = self.stage("project_gate", "blocked", ("demo.first", "NOT RUN"), ("demo.second", "NOT RUN"),
                             ancestors=("routing_stage",))
        cause = self.stage("routing_stage", "failed", ("routing", "FAIL"), kind="design")
        group, code = self.build(cause, blocked)
        self.assertEqual((self.outcome(group), code), (("blocked", None, {"demo.behavior": "NOT RUN"}), 1))
        self.assertEqual(group.failed_ancestors, ("routing_stage",))
        self.assertIn("demo.first, demo.second not judged because of routing_stage", group.checks[0].message)
        failed = self.stage("rtl", "failed", ("rtl_tests", "FAIL"), kind="design")
        group, code = self.build(cause, blocked, failed)
        self.assertEqual((self.outcome(group), code), (("blocked", None, {"demo.behavior": "NOT RUN"}), 1))
        self.assertIn("failed: rtl_tests", group.checks[0].message)

    def test_infrastructure_causes_exit_2(self):
        rows = (("demo.first", "NOT RUN"), ("demo.second", "NOT RUN"))
        cause = self.stage("routing_stage", "failed", ("routing", "NOT RUN"), kind="infrastructure")
        cases = {
            "member stage failed without judging": [self.stage("project_gate", "failed", *rows, kind="infrastructure")],
            "blocked behind it": [cause, self.stage("project_gate", "blocked", *rows, ancestors=("routing_stage",))],
        }
        for label, stages in cases.items():
            for design_failure in (False, True):
                with self.subTest(label, design_failure=design_failure):
                    extra = [self.stage("lvs_stage", "failed", ("lvs", "FAIL"), kind="design")] * design_failure
                    group, code = self.build(*stages, *extra)
                    self.assertEqual((self.outcome(group), code),
                                     (("blocked", None, {"demo.behavior": "NOT RUN"}), 2))

    def test_unexplained_gaps_are_incomplete_even_beside_a_design_failure(self):
        cases = {
            "no result": [self.stage("project_gate", "succeeded", ("demo.first",))],
            "two results": [self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second",)),
                            self.stage("again", "succeeded", ("demo.second",))],
            "warning": [self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second", "WARN"))],
            "manual": [self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second", "MANUAL"))],
            "not run in a finished stage": [self.stage("project_gate", "succeeded", ("demo.first",),
                                                       ("demo.second", "NOT RUN"))],
            "not run in a stage that failed the design": [self.stage(
                "project_gate", "failed", ("demo.first", "FAIL"), ("demo.second", "NOT RUN"), kind="design")],
            "blocked without an ancestor": [self.stage("project_gate", "blocked", ("demo.first", "NOT RUN"),
                                                       ("demo.second", "NOT RUN"))],
        }
        failure = self.stage("lvs_stage", "failed", ("lvs", "FAIL"), kind="design")
        for label, stages in cases.items():
            with self.subTest(label):
                group, code = self.build(*stages, failure)
                self.assertEqual((self.outcome(group), code),
                                 (("failed", "infrastructure", {"demo.behavior": "NOT RUN"}), 2))
                self.assertIn("demo.", group.error)

    def test_changed_member_evidence_supports_no_group_verdict(self):
        (self.run / "proof.json").write_text("changed", encoding="utf-8")
        group, code = self.build(self.stage("project_gate", "succeeded", ("demo.first",), ("demo.second",)))
        self.assertEqual((self.outcome(group), code),
                         (("failed", "infrastructure", {"demo.behavior": "NOT RUN"}), 2))
        self.assertIn("evidence is unusable", group.error)

    def test_several_groups_share_one_consistent_stage(self):
        cause = self.stage("routing_stage", "failed", ("routing", "FAIL"), kind="design")
        blocked = self.stage("project_b", "blocked", ("demo.b", "NOT RUN"), ancestors=("routing_stage",))
        good = self.stage("project_a", "succeeded", ("demo.a",))
        groups = {"demo.good": ("demo.a",), "demo.bad": ("routing",)}
        group, code = self.build(cause, good, groups=groups)
        self.assertEqual((self.outcome(group), code),
                         (("failed", "design", {"demo.good": "PASS", "demo.bad": "FAIL"}), 1))
        group, code = self.build(cause, good, blocked, groups={**groups, "demo.waiting": ("demo.b",)})
        self.assertEqual((self.outcome(group), code), (("blocked", None, {
            "demo.good": "NOT RUN", "demo.bad": "NOT RUN", "demo.waiting": "NOT RUN"}), 1))
        self.assertIn("not recorded as PASS because demo.waiting is blocked", group.checks[0].message)
        report = json.loads((self.run / "check-groups.json").read_text(encoding="utf-8"))["groups"]
        self.assertEqual([(row["outcome"], row["status"]) for row in report],
                         [("PASS", "NOT RUN"), ("FAIL", "NOT RUN"), ("blocked", "NOT RUN")])
        group, code = self.build(cause, good, blocked, groups={**groups, "demo.gap": ("demo.absent",),
                                                               "demo.waiting": ("demo.b",)})
        self.assertEqual((self.outcome(group), code), (("failed", "infrastructure", {
            "demo.good": "PASS", "demo.bad": "FAIL", "demo.gap": "NOT RUN", "demo.waiting": "NOT RUN"}), 2))


def _evidence(run_dir: Path, stage_id: str, name: str = "record.json") -> Artifact:
    path = run_dir / "stages" / stage_id / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage": stage_id, "ok": True}), encoding="utf-8")
    return Artifact(path.relative_to(run_dir).as_posix(), sha256_file(path))


def _check(check_id: str, status: CheckStatus, ev: Artifact) -> CheckResult:
    return CheckResult(check_id, status, message=f"{check_id} {status.value}",
                       evidence=(ev,), input_hashes={"input": ev.sha256})


_STAGE_CHECKS_BY_ID = {
    "synthesis": ("mapped_netlist",), "pnr": ("routing", "routing_overlap"),
    "assembly": ("assembly", "power_connectivity"), "drc": ("drc",), "drc_flat": ("drc_flat",),
    "lvs": ("lvs",), "presubmit": ("presubmit",),
    "extraction": ("parasitic_artifact", "parasitic_units", "parasitic_coverage"),
    "chip_sta": ("chip_timing_coverage", "chip_timing_setup", "chip_timing_hold", "chip_timing_limits", "chip_pad_slew",
                 "chip_timing_wire_bounds"),
    "sta": ("timing_coverage", "timing_setup", "timing_hold", "timing_limits",
            "parasitic_validation", "sdf_min", "sdf_typ", "sdf_max"),
    "rtl_tests": ("rtl_tests",), "routed_tests": ("routed_tests", "sdf_annotation_probe"),
    "project_gate": ("demo.first", "demo.second"),
}
_CANONICAL = {
    "synthesis": ("stages/synthesis/mapped.v", b"module mapped; endmodule\n"),
    "pnr": ("stages/pnr/routed.v", b"module routed; endmodule\n"),
    "assembly": ("stages/assembly/DEMO0.gds", b"GDS"),
}


class CliWiringTests(unittest.TestCase):
    """The build wires project stages, groups, tamper re-verification and publishing together."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto cli checks ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.toolchain = toolchain_file(self.root)

    def _spec(self, stage_id):
        return StageSpec(stage_id, (sys.executable, "-c", "pass"))

    def _fake_execute(self, tamper=False, tamper_snapshot=False):
        def fake(run_path: Path, specs, existing_stages=()):
            from chipauto.runner.execution import ExecutionSummary, atomic_write_json as write_json
            if len(specs) == 1 and specs[0].id == "elaboration":
                ev = _evidence(run_path, "elaboration")
                stages = (StageResult("elaboration", StageStatus.SUCCEEDED,
                                      checks=(_check("elaboration", CheckStatus.PASS, ev),), artifacts=(ev,)),)
                return ExecutionSummary(stages, (), cancelled=False)
            results = []
            for spec in specs:
                ev = _evidence(run_path, spec.id)
                artifacts = [ev]
                if spec.id == "assembly":
                    for rel, content in (("stages/assembly/DEMO0.gds", b"GDS"),
                                         ("stages/assembly/DEMO0.cdl", b"* CDL\n")):
                        target = run_path / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(content)
                        artifacts.append(Artifact(rel, sha256_file(target)))
                elif spec.id in _CANONICAL:
                    rel, content = _CANONICAL[spec.id]
                    target = run_path / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    artifacts.append(Artifact(rel, sha256_file(target)))
                checks = tuple(_check(cid, CheckStatus.PASS, ev)
                               for cid in _STAGE_CHECKS_BY_ID.get(spec.id, ()))
                results.append(StageResult(spec.id, StageStatus.SUCCEEDED, checks=checks,
                                           artifacts=tuple(artifacts)))
            if tamper:
                (run_path / "stages/assembly/DEMO0.gds").write_bytes(b"TAMPERED")
            if tamper_snapshot:
                (run_path / "inputs/project/rtl/demo.v").write_bytes(b"// TAMPERED\n")
            summary = ExecutionSummary(tuple(results), (), cancelled=False)
            write_json(run_path / "execution.json", {
                "stages": [dataclasses.asdict(s) for s in (*existing_stages, *summary.stages)],
                "cancelled": False, "complete": True})
            return summary
        return fake

    def _run_build(self, project: Path, tamper: bool = False, tamper_snapshot: bool = False) -> tuple[int, Path]:
        def fake_doctor(toolchain, output):
            output.mkdir(parents=True, exist_ok=True)
            from chipauto.runner.execution import atomic_write_json as write_json
            write_json(output / "doctor.json", {"exit_code": 0, "kind": "environment-doctor"})
            return {"exit_code": 0, "kind": "environment-doctor"}

        def fake_validate(project_, run_path, design, profile):
            ev = _evidence(run_path, "configuration")
            return _check("configuration", CheckStatus.PASS, ev), []

        patches = [
            mock.patch("chipauto.cli.doctor", side_effect=fake_doctor),
            mock.patch("chipauto.cli.validate_project_configuration", side_effect=fake_validate),
            mock.patch("chipauto.cli.elaboration_stage",
                       side_effect=lambda *a, **k: self._spec("elaboration")),
            mock.patch("chipauto.cli.execute_stages", side_effect=self._fake_execute(tamper, tamper_snapshot)),
            mock.patch("chipauto.config.pads.load_pad_map", return_value={}),
            mock.patch("chipauto.config.pads.build_pad_plan", return_value={}),
        ]
        for name, stage_id in (("technology_stage", "technology"), ("synthesis_stage", "synthesis"),
                               ("pnr_stage", "pnr"), ("assembly_stage", "assembly"),
                               ("lvs_stage", "lvs"), ("presubmit_stage", "presubmit"),
                               ("chip_sta_stage", "chip_sta"),
                               ("extraction_stage", "extraction"), ("sta_stage", "sta"),
                               ("rtl_tests_stage", "rtl_tests"), ("routed_tests_stage", "routed_tests")):
            patches.append(mock.patch(f"chipauto.cli.{name}",
                                      side_effect=lambda *a, _id=stage_id, **k: self._spec(_id)))
        patches.append(mock.patch(
            "chipauto.cli.drc_stage",
            side_effect=lambda *a, **k: self._spec("drc_flat" if k.get("flat") else "drc")))
        out = io.StringIO()
        for patcher in patches:
            patcher.start()
        try:
            with mock.patch("sys.stdout", out):
                code = cli.main(["build", str(project), "--toolchain", str(self.toolchain)])
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        runs = sorted((project.parent / "builds").iterdir())
        self.assertEqual(len(runs), 1)
        return code, runs[0]

    def test_build_with_every_check_produced_exits_zero_without_the_old_message(self):
        project = write_project(self.root / "proj")
        code, run = self._run_build(project)
        self.assertEqual(code, 0)
        result = json.loads((run / "result.json").read_text(encoding="utf-8"))
        stages = {s["id"]: s for s in result["stages"]}
        self.assertEqual({c["id"] for c in stages["chip_sta"]["checks"]}, set(_STAGE_CHECKS_BY_ID["chip_sta"]))
        self.assertTrue(set(_STAGE_CHECKS_BY_ID["chip_sta"]) <= set(MINIMUM_REQUIRED_CHECKS))
        self.assertIn("project_gate", stages)
        self.assertEqual(stages["check_groups"]["status"], "succeeded")
        self.assertEqual(stages["implementation"]["status"], "succeeded")
        self.assertEqual(stages["implementation"]["checks"], [])
        self.assertNotIn("not implemented yet", json.dumps(result))
        self.assertTrue((run / "artifacts/chip.gds").is_file())
        ids = [c["id"] for s in result["stages"] for c in s["checks"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_required_check_no_stage_produces_stays_not_run_and_names_it(self):
        text = PROJECT.replace('required_checks = ["demo.behavior"]',
                               'required_checks = ["demo.behavior", "demo.orphan"]')
        project = write_project(self.root / "proj_orphan", template=text)
        code, run = self._run_build(project)
        self.assertEqual(code, 2)
        result = json.loads((run / "result.json").read_text(encoding="utf-8"))
        impl = next(s for s in result["stages"] if s["id"] == "implementation")
        self.assertEqual((impl["status"], impl["failure_kind"]), ("failed", "infrastructure"))
        self.assertIn("demo.orphan", impl["error"])
        self.assertEqual([(c["id"], c["status"]) for c in impl["checks"]], [("demo.orphan", "NOT RUN")])

    def test_tampered_artifact_exits_two_and_publishes_nothing_from_that_stage(self):
        project = write_project(self.root / "proj_tamper")
        code, run = self._run_build(project, tamper=True)
        self.assertEqual(code, 2)
        self.assertFalse((run / "artifacts/chip.gds").exists())
        self.assertFalse((run / "artifacts/chip.cdl").exists())
        self.assertTrue((run / "artifacts/mapped.v").is_file())
        result = json.loads((run / "result.json").read_text(encoding="utf-8"))
        integrity = next(s for s in result["stages"] if s["id"] == "artifact_integrity")
        self.assertEqual((integrity["status"], integrity["failure_kind"]), ("failed", "infrastructure"))
        self.assertIn("stages/assembly/DEMO0.gds", integrity["error"])

    def test_reverify_unit_clean_then_tampered(self):
        run = self.root / "run"
        ev = _evidence(run, "assembly", "DEMO0.gds")
        stage = StageResult("assembly", StageStatus.SUCCEEDED, artifacts=(ev,))
        integrity, tampered, current = cli._reverify_recorded_artifacts(run, [stage])
        self.assertIsNone(integrity)
        self.assertEqual(tampered, set())
        self.assertEqual(current[ev.path], ev.sha256)
        (run / ev.path).write_bytes(b"changed")
        integrity, tampered, current = cli._reverify_recorded_artifacts(run, [stage])
        self.assertIsNotNone(integrity)
        self.assertEqual(tampered, {"assembly"})
        self.assertNotEqual(current[ev.path], ev.sha256)

    def test_reverify_catches_tampered_snapshot_file_and_manifest(self):
        project = write_project(self.root / "proj_snap")
        code, run = self._run_build(project, tamper_snapshot=True)
        self.assertEqual(code, 2)
        result = json.loads((run / "result.json").read_text(encoding="utf-8"))
        integrity = next((s for s in result["stages"] if s["id"] == "artifact_integrity"), None)
        self.assertIsNotNone(integrity)
        self.assertEqual((integrity["status"], integrity["failure_kind"]), ("failed", "infrastructure"))
        self.assertIn("inputs/project/rtl/demo.v", integrity["error"])

        # Also catch tampered input-manifest.json directly via _reverify_recorded_artifacts
        proj_cfg = load_project(write_project(self.root / "proj_snap2"))
        run2 = self.root / "run_snap2"
        run2.mkdir(parents=True)
        manifest = cli.snapshot_project(proj_cfg, run2)
        snap_stage = StageResult("snapshot", StageStatus.SUCCEEDED, artifacts=(manifest,))
        integrity2, tampered2, _ = cli._reverify_recorded_artifacts(run2, [snap_stage])
        self.assertIsNone(integrity2)
        self.assertEqual(tampered2, set())
        (run2 / "input-manifest.json").write_text("[]\n", encoding="utf-8")
        integrity2, tampered2, _ = cli._reverify_recorded_artifacts(run2, [snap_stage])
        self.assertIsNotNone(integrity2)
        self.assertIn("snapshot", tampered2)
        self.assertIn("input-manifest.json", integrity2.error)

    def test_with_owned_checks_appends_only_missing_rows(self):
        ev = _evidence(self.root / "run_f8", "sta")
        partial = StageResult(
            "sta", StageStatus.FAILED, failure_kind="infrastructure", error="incomplete",
            checks=(_check("timing_coverage", CheckStatus.PASS, ev),),
        )
        attached = cli._with_owned_checks(partial)
        self.assertEqual(
            [c.id for c in attached.checks],
            ["timing_coverage", "timing_setup", "timing_hold", "timing_limits",
             "parasitic_validation", "sdf_min", "sdf_typ", "sdf_max"],
        )
        self.assertEqual(attached.checks[0].status, CheckStatus.PASS)
        self.assertTrue(all(c.status == CheckStatus.NOT_RUN for c in attached.checks[1:]))


if __name__ == "__main__":
    unittest.main()
