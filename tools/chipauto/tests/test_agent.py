"""Agent support: the specification guard, the rule policy, chip.toml edits, the run log and the MCP server."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from chipauto.agent.log import RunLog, read_log
from chipauto.agent.loop import apply_action, run_agent
from chipauto.agent.mcp import Server, TOOLS
from chipauto.agent.policy import Action, Stop, decide
from chipauto.agent.workspace import Workspace, spec_changes
from chipauto.targets.librelane.project import load_project as load_ll

REPO = Path(__file__).resolve().parents[3]
PWM = REPO / "projects" / "pwm-ihp"


def summary(exit_code=1, failed=(), timing=(), flow_errors=(), stage_errors=None):
    return {"exit_code": exit_code, "verdict": "X", "failed": [{"id": i, "status": s, "message": m} for i, s, m in failed],
            "timing": list(timing), "design": {}, "flow_errors": [{"code": c, "message": ""} for c in flow_errors],
            "stage_errors": stage_errors or {}}


class PolicyTests(unittest.TestCase):
    def test_done_and_rtl_bug(self):
        self.assertEqual(decide(summary(0), "librelane", 20, set()).outcome, "done")
        stop = decide(summary(failed=[("rtl_tests", "FAIL", "test0: 0 PASS, 4 FAIL of 4")]), "librelane", 20, set())
        self.assertEqual(stop.outcome, "needs_rtl_change")

    def test_setup_far_off_is_a_spec_question_and_close_is_tuned(self):
        slow = [{"corner": "slow", "setup_ns": -0.777, "hold_ns": 0.1}]
        stop = decide(summary(failed=[("timing_setup", "FAIL", "")], timing=slow), "librelane", 0.8, set())
        self.assertIsInstance(stop, Stop)
        self.assertEqual(stop.outcome, "needs_spec_change")
        near = [{"corner": "slow", "setup_ns": -0.4, "hold_ns": 0.1}]
        first = decide(summary(failed=[("timing_setup", "FAIL", "")], timing=near), "librelane", 10, set())
        self.assertEqual((first.rule, first.librelane["PL_RESIZER_SETUP_SLACK_MARGIN"]), ("setup-margin", 0.6))
        second = decide(summary(failed=[("timing_setup", "FAIL", "")], timing=near), "librelane", 10, {"setup-margin"})
        self.assertEqual(second.librelane, {"SYNTH_STRATEGY": "DELAY 1"})

    def test_hold_and_routing_ladders_end(self):
        s = summary(failed=[("timing_hold", "FAIL", "")], timing=[{"setup_ns": 5.0, "hold_ns": -0.05}])
        self.assertEqual(decide(s, "librelane", 20, set()).rule, "hold-margin-0")
        self.assertIsInstance(decide(s, "librelane", 20, {"hold-margin-0", "hold-margin-1"}), Stop)
        r = summary(failed=[("antenna", "FAIL", "")])
        self.assertEqual(decide(r, "librelane", 20, set()).rule, "antenna-repair")
        self.assertEqual(decide(r, "librelane", 20, {"antenna-repair", "route-adjust"}, True).floorplan_scale, 1.25)

    def test_flow_stopped_at_the_power_grid_needs_permission_to_grow(self):
        s = summary(2, failed=[("lint", "NOT RUN", ""), ("timing_setup", "NOT RUN", "")], flow_errors=["PDN-0185"],
                    stage_errors={"librelane": "LibreLane exit 2"})
        self.assertEqual(decide(s, "librelane", 20, set()).outcome, "needs_spec_change")
        grow = decide(s, "librelane", 20, set(), allow_floorplan=True)
        self.assertEqual((grow.rule, grow.floorplan_scale), ("floorplan-grow-0", 1.25))
        self.assertEqual(decide(s, "librelane", 20, {"floorplan-grow-0"}, True).rule, "floorplan-grow-1")
        other = summary(2, flow_errors=["GRT-0116"], stage_errors={"librelane": "x"})
        self.assertEqual(decide(other, "librelane", 20, set(), True).outcome, "needs_review")

    def test_scl_has_no_knobs_yet(self):
        s = summary(failed=[("timing_setup", "FAIL", "")])
        self.assertEqual(decide(s, "scl_c1d", 100, set()).outcome, "out_of_rules")


@unittest.skipUnless(PWM.is_dir(), "repository projects not present")
class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ws = Workspace(PWM, self.tmp, "s1")

    def test_attempts_copy_without_builds_and_the_guard_finds_spec_changes(self):
        attempt = self.ws.new_attempt()
        self.assertFalse((attempt / "builds").exists())
        self.assertEqual(self.ws.check(attempt), [])
        apply_action(attempt / "chip.toml", Action("x", "", librelane={"PL_RESIZER_HOLD_SLACK_MARGIN": 0.2},
                                                     floorplan_scale=1.25))
        project = load_ll(attempt / "chip.toml")
        self.assertEqual(project.floorplan.die_um, (125.0, 125.0))
        self.assertEqual(project.overrides["PL_RESIZER_HOLD_SLACK_MARGIN"], 0.2)
        self.assertEqual(self.ws.check(attempt), [])  # implementation changes are allowed
        self.assertIn("+PL_RESIZER_HOLD_SLACK_MARGIN = 0.2", self.ws.diff(attempt))
        chip = attempt / "chip.toml"
        chip.write_text(chip.read_text().replace("period_ns = 20.0", "period_ns = 40.0"))
        self.assertEqual(self.ws.check(attempt), ["changes the specification: clock"])
        self.assertEqual(self.ws.check(attempt, allow_spec_changes=True), [])
        (attempt / "tb/pwm_tb.v").write_text("// gutted\n")
        self.assertIn("changes the testbench tb/pwm_tb.v", self.ws.check(attempt))

    def test_apply_action_updates_an_existing_override(self):
        attempt = self.ws.new_attempt()
        for value in (0.1, 0.3):
            apply_action(attempt / "chip.toml", Action("x", "", librelane={"GRT_ADJUSTMENT": value}))
        text = (attempt / "chip.toml").read_text()
        self.assertEqual(text.count("GRT_ADJUSTMENT"), 1)
        self.assertEqual(load_ll(attempt / "chip.toml").overrides["GRT_ADJUSTMENT"], 0.3)

    def test_spec_changes_names_sections(self):
        self.assertEqual(spec_changes({"clock": {"period_ns": 1}}, {"clock": {"period_ns": 2}}), ["clock"])
        self.assertEqual(spec_changes({"project": {"top": "a"}}, {"project": {"top": "b"}}), ["project.top"])


FAKE_CHIPAUTO = r'''
import hashlib, json, pathlib, sys, tomllib
chip = pathlib.Path(sys.argv[2]); raw = tomllib.loads(chip.read_text())
die = raw["floorplan"].get("die_um", [0, 0])[0]
run = chip.parent / "builds" / f"run-{len(list((chip.parent / 'builds').glob('run-*'))) if (chip.parent / 'builds').exists() else 0:03d}"
(run / "stages/librelane").mkdir(parents=True)
ok = die >= 120
log = run / "stages/librelane/librelane.stdout.log"
log.write_text("ok\n" if ok else "[06:44:31] ERROR    [PDN-0185] Insufficient width\n")
ev = [{"path": "stages/librelane/librelane.stdout.log", "sha256": hashlib.sha256(log.read_bytes()).hexdigest()}] if ok else []
checks = [{"id": "drc", "status": "PASS" if ok else "NOT RUN", "message": "", "evidence": ev}]
stages = [{"id": "librelane", "status": "succeeded" if ok else "failed", "checks": checks, "artifacts": [],
           "error": None if ok else "LibreLane exit 2", "failed_ancestors": []}]
(run / "result.json").write_text(json.dumps({"exit_code": 0 if ok else 2, "required_checks": ["drc"], "stages": stages}))
(run / "resolved-project.json").write_text(json.dumps({"name": raw["project"]["name"]}))
sys.exit(0 if ok else 2)
'''


@unittest.skipUnless(PWM.is_dir(), "repository projects not present")
class LoopTests(unittest.TestCase):
    def test_loop_grows_the_die_until_the_stand_in_flow_passes_and_logs_every_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = tmp / "pwm"
            shutil.copytree(PWM, project, ignore=shutil.ignore_patterns("builds"))
            chip = project / "chip.toml"
            chip.write_text(chip.read_text().replace("die_um = [100.0, 100.0]", "die_um = [80.0, 80.0]"))
            fake = tmp / "fake_chipauto.py"
            fake.write_text(FAKE_CHIPAUTO)
            result = run_agent(project, tmp / "runs", max_attempts=5, allow_floorplan=True,
                               chipauto=[sys.executable, str(fake)], echo=lambda *_: None)
            self.assertEqual((result["outcome"], result["attempts"], result["best_exit_code"]), ("done", 3, 0))
            self.assertIn("die_um = [125.0, 125.0]", result["diff"])
            self.assertIn("die_um = [80.0, 80.0]", chip.read_text())  # the original is untouched
            kinds = [r["kind"] for r in read_log(Path(result["log"]))]
            self.assertEqual(kinds, ["session", "attempt", "decision", "attempt", "decision", "attempt", "decision", "end"])
            records = read_log(Path(result["log"]))
            self.assertEqual(records[3]["change"]["edits"], {"floorplan.die_um": [100.0, 100.0]})
            self.assertEqual(records[1]["result"]["flow_errors"][0]["code"], "PDN-0185")

    def test_without_permission_the_loop_stops_after_one_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = tmp / "pwm"
            shutil.copytree(PWM, project, ignore=shutil.ignore_patterns("builds"))
            chip = project / "chip.toml"
            chip.write_text(chip.read_text().replace("die_um = [100.0, 100.0]", "die_um = [80.0, 80.0]"))
            fake = tmp / "fake_chipauto.py"
            fake.write_text(FAKE_CHIPAUTO)
            result = run_agent(project, tmp / "runs", chipauto=[sys.executable, str(fake)], echo=lambda *_: None)
            self.assertEqual((result["outcome"], result["attempts"]), ("needs_spec_change", 1))


@unittest.skipUnless(PWM.is_dir(), "repository projects not present")
class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        shutil.copytree(PWM, self.tmp / "projects/pwm", ignore=shutil.ignore_patterns("builds"))
        (self.tmp / "fake_chipauto.py").write_text(FAKE_CHIPAUTO)
        self.log = self.tmp / "log.jsonl"
        self.server = Server(self.tmp, self.log, chipauto=[sys.executable, str(self.tmp / "fake_chipauto.py")])

    def rpc(self, messages):
        out = io.StringIO()
        self.server.serve(io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n"), out)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def call(self, name, **arguments):
        reply = self.rpc([{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}])[0]
        result = reply["result"]
        return result["isError"], result["content"][0]["text"]

    def test_handshake_and_tool_list(self):
        replies = self.rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                           "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "nope"}])
        self.assertEqual(len(replies), 3)  # the notification gets no answer
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "chipauto")
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]}, {t["name"] for t in TOOLS})
        self.assertEqual(replies[2]["error"]["code"], -32601)

    def test_attempt_edit_build_and_guards(self):
        error, text = self.call("list_projects")
        self.assertFalse(error)
        self.assertEqual(json.loads(text)[0]["project"], "projects/pwm")
        error, text = self.call("new_attempt", project="projects/pwm")
        attempt = json.loads(text)["attempt"]
        self.assertTrue(attempt.startswith("agent-runs/pwm-"))
        chip = (self.tmp / attempt / "chip.toml").read_text()
        error, text = self.call("write_file", attempt=attempt, path="chip.toml",
                                content=chip.replace("period_ns = 20.0", "period_ns = 50.0"))
        self.assertTrue(error)
        self.assertIn("refused and undone: changes the specification: clock", text)
        self.assertIn("period_ns = 20.0", (self.tmp / attempt / "chip.toml").read_text())
        error, text = self.call("write_file", attempt=attempt, path="tb/pwm_tb.v", content="// no checks\n")
        self.assertTrue(error)
        error, text = self.call("write_file", attempt=attempt, path="../escape.v", content="x")
        self.assertTrue(error)
        error, text = self.call("write_file", attempt="projects/pwm", path="chip.toml", content=chip)
        self.assertTrue(error)  # the original project is never writable
        error, text = self.call("write_file", attempt=attempt, path="chip.toml",
                                content=chip.replace("die_um = [100.0, 100.0]", "die_um = [130.0, 130.0]"))
        self.assertFalse(error, text)
        error, text = self.call("build", project=attempt)
        self.assertFalse(error, text)
        self.assertEqual(json.loads(text)["exit_code"], 0)
        error, text = self.call("diff", attempt=attempt)
        self.assertIn("+die_um = [130.0, 130.0]", text)
        error, text = self.call("read_file", path="/etc/passwd")
        self.assertTrue(error)
        error, text = self.call("suggest", project=attempt)
        self.assertEqual(json.loads(text)["stop"], "done")
        kinds = [r["kind"] for r in read_log(self.log)]
        self.assertEqual(kinds.count("tool"), 11)
        self.assertIn("attempt", kinds)


class LogTests(unittest.TestCase):
    def test_records_carry_schema_and_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = RunLog(Path(tmp) / "a/log.jsonl", "abc")
            log.write("session", x=1)
            record = read_log(Path(tmp) / "a/log.jsonl")[0]
            self.assertEqual((record["schema"], record["session"], record["kind"], record["x"]),
                             ("chipauto.agent.log/1", "abc", "session", 1))


if __name__ == "__main__":
    unittest.main()
