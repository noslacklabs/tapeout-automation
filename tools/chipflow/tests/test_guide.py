"""The guided flow (spec, draft project), its MCP tools and prompt, the model policy and JSON output."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from chipflow import guide
from chipflow.agent.log import read_log
from chipflow.agent.loop import run_agent
from chipflow.agent.mcp import Server
from chipflow.agent.model import ModelError, ModelPolicy, to_decision
from chipflow.agent.policy import Action, Stop
from chipflow.cli import main

sys.path.insert(0, str(Path(__file__).parent))
from test_agent import FAKE_CHIPFLOW, PWM, summary  # noqa: E402

IVERILOG = os.environ.get("CHIPFLOW_TEST_IVERILOG_BIN")


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class SpecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.spec = guide.example_spec()

    def test_questions_cover_the_interview_and_the_example_is_valid(self):
        q = guide.questions()
        self.assertEqual([x["id"] for x in q["questions"]],
                         ["summary", "target", "inputs", "outputs", "clock", "reset", "behaviour", "size", "name"])
        self.assertIn("6 input bits", q["limits"]["scl_c1d"]["pins"])
        self.assertTrue(guide.check_spec(q["example"])["ok"])
        self.assertEqual(tomllib.loads(q["example"])["behaviour"], self.spec["behaviour"])

    def test_problems_are_named(self):
        bad = dict(self.spec, name="Bad Name", top="module", behaviour=[],
                   clock={"port": "clk", "period_ns": 0}, inputs=[{"name": "duty", "width": 99}, {"name": "clk"}])
        problems = " | ".join(guide.check_spec(bad)["problems"])
        for part in ("name:", "top:", "period_ns", "width must be", "declared twice", "behaviour:"):
            self.assertIn(part, problems)
        self.assertEqual(guide.check_spec(dict(self.spec, clock={"frequency_mhz": 25}))["spec"]["clock"]["period_ns"], 40.0)

    def test_scl_pin_budget(self):
        wide = dict(self.spec, target="scl_c1d", inputs=[{"name": "data", "width": 8}])
        self.assertIn("pins:", " ".join(guide.check_spec(wide)["problems"]))
        self.assertTrue(guide.check_spec(dict(self.spec, target="scl_c1d"))["ok"])

    def test_create_writes_a_draft_whose_project_matches_the_spec(self):
        result = guide.create_project(self.spec, self.tmp / "pwm")
        project = self.tmp / "pwm"
        self.assertTrue(guide.is_draft(project))
        self.assertEqual(sorted(result["written"]), sorted(["spec.toml", "rtl/pwm_top.v", "tb/pwm_top_tb.v", "chip.toml",
                                                            ".gitignore", "AGENTS.md", guide.DRAFT]))
        from chipflow.targets.librelane.project import load_project
        loaded = load_project(project / "chip.toml")
        self.assertEqual(loaded.top, "pwm_top")
        raw = tomllib.loads((project / "chip.toml").read_text())
        self.assertEqual(raw["verification"]["rtl_tests"][0]["expected_passes"], 4)
        self.assertEqual([p["port"] for p in raw["io"]["inputs"]], ["rst_n", "duty"])
        rtl = (project / "rtl/pwm_top.v").read_text()
        self.assertIn("input  wire [3:0] duty", rtl)
        self.assertEqual((project / "tb/pwm_top_tb.v").read_text().count('check(1\'b0, "'), 4)
        # a changed spec replaces chip.toml but keeps the agent's RTL
        (project / "rtl/pwm_top.v").write_text("// mine\n")
        changed = dict(self.spec, clock={"port": "clk", "period_ns": 25.0})
        with self.assertRaises(guide.SpecError):
            guide.create_project(changed, project)
        guide.create_project(changed, project, force=True)
        self.assertEqual((project / "rtl/pwm_top.v").read_text(), "// mine\n")
        self.assertIn("period_ns = 25.0", (project / "chip.toml").read_text())

    def test_scl_create_writes_pads(self):
        result = guide.create_project(dict(self.spec, target="scl_c1d"), self.tmp / "pwm-scl")
        self.assertIn("pads.toml", result["written"])

    @unittest.skipUnless(IVERILOG, "set CHIPFLOW_TEST_IVERILOG_BIN")
    def test_skeletons_compile_and_every_check_starts_failing(self):
        guide.create_project(self.spec, self.tmp / "pwm")
        project = self.tmp / "pwm"
        sim = self.tmp / "sim"
        subprocess.run([str(Path(IVERILOG) / "iverilog"), "-g2012", "-o", str(sim), str(project / "rtl/pwm_top.v"),
                        str(project / "tb/pwm_top_tb.v")], check=True)
        out = subprocess.run([str(Path(IVERILOG) / "vvp"), str(sim)], capture_output=True, text=True, check=True).stdout
        self.assertEqual((out.count("FAIL:"), out.count("PASS:")), (4, 0))

    def test_cli(self):
        code, out, _ = run_cli(["spec", "questions", "--json"])
        spec = self.tmp / "spec.toml"
        spec.write_text(json.loads(out)["example"])
        self.assertEqual(run_cli(["spec", "check", str(spec)])[0], 0)
        code, out, _ = run_cli(["spec", "create", str(spec), str(self.tmp / "p"), "--json"])
        self.assertEqual((code, json.loads(out)["next"][2].startswith("chipflow build")), (0, True))
        self.assertEqual(run_cli(["spec", "create", str(spec), str(self.tmp / "p")])[0], 2)  # not empty
        bad = self.tmp / "bad.toml"
        bad.write_text('name = "x"\n')
        code, out, _ = run_cli(["spec", "check", str(bad), "--json"])
        self.assertEqual((code, json.loads(out)["ok"]), (1, False))


class McpGuidedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "fake_chipflow.py").write_text(FAKE_CHIPFLOW)
        self.server = Server(self.tmp, self.tmp / "log.jsonl", chipflow=[sys.executable, str(self.tmp / "fake_chipflow.py")])

    def rpc(self, method, params=None):
        out = io.StringIO()
        self.server.serve(io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}) + "\n"), out)
        return json.loads(out.getvalue())

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        return result["isError"], result["content"][0]["text"]

    def test_prompt(self):
        self.assertIn("prompts", self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["capabilities"])
        self.assertEqual(self.rpc("prompts/list")["result"]["prompts"][0]["name"], "design_chip")
        text = self.rpc("prompts/get", {"name": "design_chip", "arguments": {"idea": "a UART"}})["result"]["messages"][0]["content"]["text"]
        self.assertIn("Their idea: a UART", text)
        self.assertIn("create_project", text)
        self.assertEqual(self.rpc("prompts/get", {"name": "nope"})["error"]["code"], -32602)

    def test_guided_flow_and_draft_guards(self):
        error, text = self.call("spec_questions")
        spec = json.loads(text)["example"].replace("[clock]", "[floorplan]\ndie_um = 120.0\n\n[clock]")
        self.assertFalse(json.loads(self.call("check_spec", spec="name = 1")[1])["ok"])
        self.assertTrue(json.loads(self.call("check_spec", spec=spec)[1])["ok"])
        error, text = self.call("create_project", spec=spec, directory="../escape")
        self.assertTrue(error)
        error, text = self.call("create_project", spec=spec, directory="chips/pwm")
        self.assertFalse(error, text)
        self.assertEqual(json.loads(text)["project"], "chips/pwm")
        # drafts: rtl/ and tb/ writable in place, nothing else
        self.assertFalse(self.call("write_file", attempt="chips/pwm", path="rtl/pwm_top.v", content="module pwm_top; endmodule\n")[0])
        self.assertTrue(self.call("write_file", attempt="chips/pwm", path="chip.toml", content="x")[0])
        self.assertTrue(self.call("write_file", attempt="chips/pwm", path="../x/rtl/a.v", content="x")[0])
        self.assertTrue(self.call("finish_project", project="chips/pwm")[0])  # no passing build yet
        error, text = self.call("build", project="chips/pwm")
        self.assertEqual(json.loads(text)["exit_code"], 0)
        error, text = self.call("agent_loop", project="chips/pwm", max_attempts=2)
        self.assertEqual(json.loads(text)["outcome"], "done")
        self.assertTrue(json.loads(text)["log"].startswith("agent-runs/"))
        self.assertFalse(self.call("finish_project", project="chips/pwm")[0])
        self.assertTrue(self.call("write_file", attempt="chips/pwm", path="rtl/pwm_top.v", content="x")[0])
        # replace only works on drafts
        self.assertTrue(self.call("create_project", spec=spec, directory="chips/pwm", replace=True)[0])


def reply(content):
    return lambda url, body, headers, timeout: {"choices": [{"message": {"content": content}}]}


class ModelTests(unittest.TestCase):
    def test_answers_are_checked_before_use(self):
        failing = summary(1, [("timing_setup", "FAIL", "")])
        policy = ModelPolicy("http://localhost:1/v1", "m", post=reply(
            '```json\n{"action": "setup-margin", "edits": {"librelane.PL_RESIZER_SETUP_SLACK_MARGIN": 0.3}, "reason": "r"}\n```'))
        answer, _ = policy.ask({"attempt": 1})
        decision = to_decision(answer, failing, set(), False)
        self.assertEqual((decision.rule, decision.librelane), ("setup-margin", {"PL_RESIZER_SETUP_SLACK_MARGIN": 0.3}))
        with self.assertRaises(ModelError):
            to_decision(answer, failing, {"setup-margin"}, False)  # repeats a change
        with self.assertRaises(ModelError):
            to_decision({"action": "grow", "edits": {"floorplan.die_um": [150, 150]}, "reason": "r"}, failing, set(), False)
        grow = to_decision({"action": "grow", "edits": {"floorplan.die_um": [150, 150]}, "reason": "r"}, failing, set(), True)
        self.assertEqual(grow.floorplan, {"die_um": [150.0, 150.0]})
        with self.assertRaises(ModelError):
            to_decision({"stop": "done", "reason": "r"}, failing, set(), False)  # claims done while failing
        self.assertIsInstance(to_decision({"stop": "needs_review", "reason": "r"}, failing, set(), False), Stop)
        for bad in ("no json here", '{"action": "x", "edits": {"clock.period_ns": 5}, "reason": "r"}'):
            with self.assertRaises(ModelError):
                ModelPolicy("http://x/v1", "m", post=reply(bad)).ask({})
        def down(*_):
            raise OSError("connection refused")
        with self.assertRaises(ModelError):
            ModelPolicy("http://x/v1", "m", post=down).ask({})
        with self.assertRaises(ModelError):
            ModelPolicy("file:///etc/passwd", "m")

    @unittest.skipUnless(PWM.is_dir(), "repository projects not present")
    def test_loop_uses_the_model_and_falls_back_to_the_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = tmp / "pwm"
            shutil.copytree(PWM, project, ignore=shutil.ignore_patterns("builds"))
            chip = project / "chip.toml"
            chip.write_text(chip.read_text().replace("die_um = [100.0, 100.0]", "die_um = [80.0, 80.0]"))
            (tmp / "fake.py").write_text(FAKE_CHIPFLOW)
            asked = []
            answers = iter(['{"action": "grow-to-130", "edits": {"floorplan.die_um": [130, 130]}, "reason": "PDN-0185"}',
                            "not json"])

            def post(url, body, headers, timeout):
                asked.append(json.loads(body["messages"][1]["content"]))
                return {"choices": [{"message": {"content": next(answers)}}]}

            result = run_agent(project, tmp / "runs", max_attempts=3, allow_floorplan=True,
                               chipflow=[sys.executable, str(tmp / "fake.py")], echo=lambda *_: None,
                               model=ModelPolicy("http://localhost:1/v1", "chipflow-test", post=post))
            self.assertEqual((result["outcome"], result["attempts"]), ("done", 2))
            self.assertIn("die_um = [130.0, 130.0]", result["diff"])
            self.assertEqual(set(asked[0]), {"specification", "attempt", "implementation", "earlier_changes", "result"})
            self.assertEqual(asked[1]["earlier_changes"][0]["edits"], {"floorplan.die_um": [130, 130]})
            records = read_log(Path(result["log"]))
            self.assertEqual([r.get("actor") for r in records if r["kind"] == "decision"], ["model", "rules"])
            self.assertEqual([r["kind"] for r in records].count("model_fallback"), 1)
            self.assertEqual(records[0]["settings"]["policy"], "model")


@unittest.skipUnless(PWM.is_dir(), "repository projects not present")
class JsonCliTests(unittest.TestCase):
    def test_report_init_and_agent_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            code, out, _ = run_cli(["init", str(tmp / "starter"), "--target", "librelane", "--json"])
            self.assertEqual((code, json.loads(out)["next"].startswith("chipflow build")), (0, True))
            project = tmp / "pwm"
            shutil.copytree(PWM, project, ignore=shutil.ignore_patterns("builds"))
            (tmp / "fake.py").write_text(FAKE_CHIPFLOW)
            result = run_agent(project, tmp / "runs", chipflow=[sys.executable, str(tmp / "fake.py")], echo=lambda *_: None,
                               max_attempts=1)
            run = sorted(Path(result["best_attempt"]).glob("builds/run-*"))[-1]
            code, out, _ = run_cli(["report", str(run), "--format", "json"])
            data = json.loads(out)
            self.assertEqual((code, data["exit_code"], data["verdict"]), (0, 2, "INCOMPLETE"))  # the stand-in fails a 100 um die
            code, out, err = run_cli(["agent", str(project), "--json", "--max-attempts", "1", "--out", str(tmp / "r2"),
                                      "--model-url", "http://localhost:1/v1"])
            self.assertEqual(code, 2)
            self.assertIn("--model-url needs --model", err)


if __name__ == "__main__":
    unittest.main()
