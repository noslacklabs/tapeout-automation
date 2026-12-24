"""chipflow dataset export: which decisions become examples, privacy filters, splits and the example format."""
from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from chipflow.agent.log import RunLog
from chipflow.agent.loop import run_agent
from chipflow.cli import main
from chipflow.dataset import check_example, export, score, scrub

REPO = Path(__file__).resolve().parents[3]
PWM = REPO / "projects" / "pwm-ihp"
sys.path.insert(0, str(Path(__file__).parent))
from test_agent import FAKE_CHIPFLOW  # noqa: E402


def agent_log(tmp: Path, die: str, allow: bool) -> Path:
    project = tmp / f"pwm-{die}-{allow}"
    shutil.copytree(PWM, project, ignore=shutil.ignore_patterns("builds"))
    chip = project / "chip.toml"
    chip.write_text(chip.read_text().replace("die_um = [100.0, 100.0]", f"die_um = [{die}, {die}]"))
    fake = tmp / "fake.py"
    fake.write_text(FAKE_CHIPFLOW)
    log = tmp / "logs" / f"{project.name}.jsonl"
    run_agent(project, tmp / "runs", allow_floorplan=allow, log_path=log, chipflow=[sys.executable, str(fake)],
              echo=lambda *_: None)
    return log


@unittest.skipUnless(PWM.is_dir(), "repository projects not present")
class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.passing = agent_log(self.tmp, "80.0", True)      # grows twice, then passes
        self.locked = agent_log(self.tmp, "80.0", False)      # stops at once: growing not allowed

    def read(self, path):
        return [json.loads(line) for line in Path(path).read_text().splitlines()]

    def test_examples_follow_the_path_and_carry_the_state_a_model_needs(self):
        manifest = export([self.passing, self.locked], self.tmp / "ds", val_fraction=0.0)
        self.assertEqual(manifest["kinds"], {"action": 2, "stop": 2})
        rows = self.read(self.tmp / "ds/train.jsonl") + self.read(self.tmp / "ds/val.jsonl")
        self.assertEqual([check_example(r) for r in rows], [[]] * 4)
        first = next(r for r in rows if r["metadata"]["attempt"] == 1 and r["metadata"]["kind"] == "action")
        state = json.loads(first["messages"][1]["content"])
        answer = json.loads(first["messages"][2]["content"])
        self.assertEqual(state["specification"]["clock"], {"port": "clk", "period_ns": 20.0})
        self.assertEqual(state["implementation"]["floorplan"]["die_um"], [80.0, 80.0])
        self.assertEqual(state["result"]["tool_errors"], ["PDN-0185"])
        self.assertEqual(answer["edits"], {"floorplan.die_um": [100.0, 100.0]})
        second = next(r for r in rows if r["metadata"]["attempt"] == 2)
        self.assertEqual(json.loads(second["messages"][1]["content"])["earlier_changes"][0]["then_exit_code"], 2)
        done = next(r for r in rows if json.loads(r["messages"][2]["content"]).get("stop") == "done")
        self.assertEqual(done["metadata"]["session_outcome"], "done")
        self.assertNotIn(str(self.tmp), json.dumps(rows))  # no absolute paths anywhere
        info = json.loads((self.tmp / "ds/dataset_info.json").read_text())
        self.assertEqual(info["chipflow_agent"]["formatting"], "sharegpt")

    def test_changes_from_failed_sessions_and_private_targets_are_left_out(self):
        log = self.tmp / "logs/failing.jsonl"
        lines = [json.loads(l) for l in self.passing.read_text().splitlines()]
        for record in lines:
            if record["kind"] == "end":
                record["outcome"] = "out_of_rules"
        log.write_text("\n".join(json.dumps(r) for r in lines if not (r["kind"] == "decision"
                       and "stop" in r and r["stop"]["outcome"] == "done")) + "\n")
        manifest = export([log], self.tmp / "ds1")
        self.assertEqual(manifest["examples"], 0)
        self.assertEqual(manifest["skipped"], {"change in a session that never passed": 2})
        self.assertEqual(export([log], self.tmp / "ds2", include_unverified=True)["examples"], 2)
        scl = self.tmp / "logs/scl.jsonl"
        scl.write_text(self.locked.read_text().replace('"target": "librelane"', '"target": "scl_c1d"'))
        self.assertEqual(export([scl], self.tmp / "ds3")["skipped"], {"private target scl_c1d": 1})
        self.assertTrue(export([scl], self.tmp / "ds4", include_private=True)["examples"] == 1)

    def test_sessions_are_not_split_and_duplicates_are_dropped(self):
        manifest = export([self.passing, self.passing, self.locked], self.tmp / "ds", val_fraction=0.5)
        self.assertEqual(manifest["skipped"]["duplicate"], 3)
        train = {r["metadata"]["session"] for r in self.read(self.tmp / "ds/train.jsonl")}
        val = {r["metadata"]["session"] for r in self.read(self.tmp / "ds/val.jsonl")}
        self.assertFalse(train & val)
        self.assertTrue(val)

    def test_cli(self):
        self.assertEqual(main(["dataset", "export", str(self.passing), "--out", str(self.tmp / "c")]), 0)
        self.assertEqual(main(["dataset", "export", str(self.tmp / "nope.jsonl"), "--out", str(self.tmp / "d")]), 2)


    def test_score_compares_replies_with_the_labels(self):
        export([self.passing, self.locked], self.tmp / "s", val_fraction=0.0)
        rows = self.read(self.tmp / "s/train.jsonl") + self.read(self.tmp / "s/val.jsonl")
        data = self.tmp / "all.jsonl"
        data.write_text("".join(json.dumps(r) + "\n" for r in rows))
        perfect = self.tmp / "perfect.jsonl"
        perfect.write_text("".join(json.dumps({"id": r["metadata"]["id"], "output": "```json\n" + r["messages"][2]["content"] + "\n```"}) + "\n"
                                   for r in rows))
        result = score(data, perfect)
        self.assertEqual((result["valid"], result["decision"], result["exact"]), (1.0, 1.0, 1.0))
        bad = self.tmp / "bad.jsonl"
        bad.write_text(json.dumps({"id": rows[0]["metadata"]["id"],
                                   "output": '{"action": "x", "edits": {"clock.period_ns": 20}, "reason": "r"}'}) + "\n"
                       + json.dumps({"id": "other", "output": "no"}) + "\n")
        result = score(data, bad)
        self.assertEqual((result["valid"], result["missing"], result["unknown_ids"]), (0.0, len(rows) - 1, ["other"]))
        self.assertEqual(main(["dataset", "score", str(data), "--predictions", str(perfect)]), 0)
        self.assertEqual(main(["dataset", "score", str(data), "--predictions", str(self.tmp / "none")]), 2)

class CheckTests(unittest.TestCase):
    def example(self, answer):
        return {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "{}"},
                             {"role": "assistant", "content": json.dumps(answer)}]}

    def test_rejects_spec_edits_unknown_stops_and_paths(self):
        self.assertEqual(check_example(self.example({"stop": "done", "reason": "ok"})), [])
        self.assertTrue(check_example(self.example({"action": "x", "edits": {"clock.period_ns": 40}, "reason": ""})))
        self.assertTrue(check_example(self.example({"action": "x", "edits": {"floorplan.clock": 1}, "reason": ""})))
        self.assertTrue(check_example(self.example({"stop": "give_up", "reason": ""})))
        self.assertTrue(check_example(self.example({"stop": "done", "reason": "see /home/me/run"})))
        self.assertEqual(scrub("log at /tmp/x/run-1/a.log, fine"), "log at <path>, fine")


if __name__ == "__main__":
    unittest.main()
